"""Unified maintenance engine for heterogeneous vendor local stores.

Executes the declarative rules in `agentlogs.vendors`:
- SqliteColumnCapRule  — cap oversized text columns + disk-gated VACUUM
- SqliteRetentionRule  — archive-before-prune (verified .db.zst) + DELETE + VACUUM
- DirAgePruneRule      — subtree-mtime + open-file-checked directory pruning

Dry-run by default. Archive-before-prune rules fail closed when the archive
destination is unmounted, low on space, or fails PRAGMA integrity_check.
"""

from __future__ import annotations

import datetime as dt
import os
import shutil
import sqlite3
import stat
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from .snapshot import snapshot_db
from .vendors import (
    DirAgePruneRule,
    SqliteColumnCapRule,
    SqliteRetentionRule,
    VendorSpec,
    default_vendor_specs,
)

DEFAULT_ARCHIVE_DEST = Path("/Volumes/2TBPNY/agentlogs-archive")
VACUUM_HEADROOM_BYTES = 4 * 1024 * 1024 * 1024  # 4 GiB, same gate as prune.py
SQLITE_BUSY_TIMEOUT_MS = 30_000


@dataclass(frozen=True)
class StoreActionResult:
    vendor: str
    rule_name: str
    kind: str
    status: str  # dry-run | applied | noop | absent | degraded | refused
    items: int
    bytes_before: int
    bytes_after: int
    archive_path: str | None = None
    note: str = ""

    @property
    def bytes_saved(self) -> int:
        return max(0, self.bytes_before - self.bytes_after)


def _free_bytes(path: Path) -> int:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return shutil.disk_usage(probe).free


def _db_footprint_bytes(db_path: Path) -> int:
    total = 0
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{db_path}{suffix}")
        if p.exists():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total


def _freelist_bytes(con: sqlite3.Connection) -> int:
    """Pages already free inside the file; the rule's VACUUM returns them too."""
    pages = con.execute("PRAGMA freelist_count").fetchone()[0]
    return int(pages) * int(con.execute("PRAGMA page_size").fetchone()[0])


def _dry_run_after(before: int, estimate: int) -> int:
    return max(0, before - estimate)


def _dest_mounted(dest: Path) -> bool:
    if dest.anchor == "/" and str(dest).startswith("/Volumes/"):
        parts = dest.parts
        if len(parts) < 3:
            return False
        vol = Path(parts[0]) / parts[1] / parts[2]
        return vol.is_dir() and os.path.ismount(vol)
    return dest.parent.exists() or dest.exists()


def _checkpoint_wal(con: sqlite3.Connection) -> None:
    """Truncate WAL after VACUUM/UPDATE so reclaimed pages return to the OS immediately."""
    try:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.OperationalError:
        pass


def _vacuum_if_room(con: sqlite3.Connection, db_path: Path) -> tuple[bool, str]:
    size = db_path.stat().st_size if db_path.exists() else 0
    need = size * 2 + VACUUM_HEADROOM_BYTES
    free = _free_bytes(db_path.parent)
    if free <= need:
        _checkpoint_wal(con)
        return (
            False,
            f"[DEGRADED] VACUUM skipped: free {free // 1_048_576}MB <= need {need // 1_048_576}MB",
        )
    try:
        con.execute("VACUUM")
        _checkpoint_wal(con)
        return True, "vacuumed"
    except sqlite3.OperationalError as exc:
        _checkpoint_wal(con)
        return False, f"[DEGRADED] VACUUM skipped (busy/locked): {exc}"


def _archive_sqlite_db(
    db_path: Path,
    dest: Path,
    subdir: str,
    *,
    now: float,
) -> tuple[Path | None, str]:
    """Snapshot, integrity_check, and zstd-compress `db_path` into `dest/subdir`."""
    if not _dest_mounted(dest):
        return None, f"archive destination not mounted: {dest}"
    size = db_path.stat().st_size
    need = int(size * 1.5)
    free = _free_bytes(dest)
    if free < need:
        return (
            None,
            f"archive free {free // 1_048_576}MB < need {need // 1_048_576}MB",
        )
    out_dir = dest / subdir if subdir else dest
    out_dir.mkdir(parents=True, exist_ok=True)
    day = dt.datetime.fromtimestamp(now, tz=dt.timezone.utc).strftime("%Y-%m-%d")
    raw_out = out_dir / f"{db_path.stem}-{day}.db"
    zst_out = Path(f"{raw_out}.zst")

    try:
        snapshot_db(db_path, raw_out, no_lock=True)
        vcon = sqlite3.connect(str(raw_out))
        try:
            vcon.execute("PRAGMA cache_size = -524288")
            ok = vcon.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            vcon.close()
        if ok != "ok":
            raw_out.unlink(missing_ok=True)
            return None, f"integrity_check failed on archive snapshot: {ok}"
        subprocess.run(
            ["zstd", "-T0", "-q", "--rm", "-f", str(raw_out)],
            check=True,
        )
        if not zst_out.exists() or zst_out.stat().st_size == 0:
            return None, f"compressed archive missing or empty: {zst_out}"
        return zst_out, "archived"
    except Exception as exc:  # noqa: BLE001 — fail closed on any archive error
        raw_out.unlink(missing_ok=True)
        return None, f"archive failed: {exc}"


def _run_column_cap(
    vendor: str,
    rule: SqliteColumnCapRule,
    *,
    apply: bool,
) -> StoreActionResult:
    if not rule.db_path.is_file():
        return StoreActionResult(
            vendor=vendor,
            rule_name=rule.name,
            kind="sqlite_column_cap",
            status="absent",
            items=0,
            bytes_before=0,
            bytes_after=0,
        )
    before = _db_footprint_bytes(rule.db_path)
    where_clause = " OR ".join(f"LENGTH({c}) > :cap" for c in rule.columns)
    set_clause = ", ".join(f"{c} = substr({c}, 1, :cap)" for c in rule.columns)

    con = sqlite3.connect(
        str(rule.db_path),
        timeout=SQLITE_BUSY_TIMEOUT_MS / 1000.0,
        isolation_level=None,
    )
    try:
        con.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
        count = int(
            con.execute(
                f"SELECT COUNT(*) FROM {rule.table} WHERE {where_clause}",
                {"cap": rule.max_chars},
            ).fetchone()[0]
        )
        if count == 0:
            if apply:
                _checkpoint_wal(con)
            after = _db_footprint_bytes(rule.db_path)
            return StoreActionResult(
                vendor=vendor,
                rule_name=rule.name,
                kind="sqlite_column_cap",
                status="noop",
                items=0,
                bytes_before=before,
                bytes_after=after,
            )
        if not apply:
            trimmed = sum(
                int(con.execute(
                    f"SELECT COALESCE(SUM(LENGTH(CAST({c} AS BLOB)) "
                    f"- LENGTH(CAST(substr({c}, 1, :cap) AS BLOB))), 0) "
                    f"FROM {rule.table} WHERE LENGTH({c}) > :cap",
                    {"cap": rule.max_chars},
                ).fetchone()[0])
                for c in rule.columns
            )
            return StoreActionResult(
                vendor=vendor,
                rule_name=rule.name,
                kind="sqlite_column_cap",
                status="dry-run",
                items=count,
                bytes_before=before,
                bytes_after=_dry_run_after(before, trimmed + _freelist_bytes(con)),
                note=f"would cap {count:,} rows at {rule.max_chars:,} chars",
            )
        try:
            con.execute("BEGIN IMMEDIATE")
            cur = con.execute(
                f"UPDATE {rule.table} SET {set_clause} WHERE {where_clause}",
                {"cap": rule.max_chars},
            )
            changed = cur.rowcount if cur.rowcount is not None else count
            con.execute("COMMIT")
        except sqlite3.OperationalError as exc:
            try:
                con.execute("ROLLBACK")
            except sqlite3.OperationalError:
                pass
            return StoreActionResult(
                vendor=vendor,
                rule_name=rule.name,
                kind="sqlite_column_cap",
                status="degraded",
                items=0,
                bytes_before=before,
                bytes_after=_db_footprint_bytes(rule.db_path),
                note=f"[DEGRADED] UPDATE skipped (busy/locked): {exc}",
            )
        vac_ok, vac_note = _vacuum_if_room(con, rule.db_path)
    finally:
        con.close()

    after = _db_footprint_bytes(rule.db_path)
    return StoreActionResult(
        vendor=vendor,
        rule_name=rule.name,
        kind="sqlite_column_cap",
        status="applied" if vac_ok else "degraded",
        items=changed,
        bytes_before=before,
        bytes_after=after,
        note=vac_note,
    )


def _run_sqlite_retention(
    vendor: str,
    rule: SqliteRetentionRule,
    *,
    dest: Path,
    keep_days: int,
    apply: bool,
    now: float,
) -> StoreActionResult:
    if not rule.db_path.is_file():
        return StoreActionResult(
            vendor=vendor,
            rule_name=rule.name,
            kind="sqlite_retention",
            status="absent",
            items=0,
            bytes_before=0,
            bytes_after=0,
        )
    effective_days = rule.default_keep_days if rule.default_keep_days is not None else keep_days
    cutoff_s = now - effective_days * 86400
    cutoff = int(cutoff_s * 1000) if rule.cutoff_unit == "ms" else int(cutoff_s)
    before = _db_footprint_bytes(rule.db_path)

    con = sqlite3.connect(
        str(rule.db_path),
        timeout=SQLITE_BUSY_TIMEOUT_MS / 1000.0,
        isolation_level=None,
    )
    try:
        con.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
        items = int(con.execute(rule.count_sql, {"cutoff": cutoff}).fetchone()[0])
        if items == 0 and apply:
            _checkpoint_wal(con)
        estimate = 0
        if items and not apply:
            estimate = int(con.execute(rule.estimate_sql, {"cutoff": cutoff}).fetchone()[0])
            estimate += _freelist_bytes(con)
    finally:
        con.close()

    if items == 0:
        after = _db_footprint_bytes(rule.db_path)
        return StoreActionResult(
            vendor=vendor,
            rule_name=rule.name,
            kind="sqlite_retention",
            status="noop",
            items=0,
            bytes_before=before,
            bytes_after=after,
            note=f"0 records older than {effective_days}d",
        )

    if not apply:
        note = f"would prune {items:,} records older than {effective_days}d"
        if rule.archive_before_prune:
            note += f" (after verified archive -> {dest / rule.archive_subdir})"
        return StoreActionResult(
            vendor=vendor,
            rule_name=rule.name,
            kind="sqlite_retention",
            status="dry-run",
            items=items,
            bytes_before=before,
            bytes_after=_dry_run_after(before, estimate),
            note=note,
        )

    archive_path: str | None = None
    if rule.archive_before_prune:
        zst_path, err = _archive_sqlite_db(
            rule.db_path, dest, rule.archive_subdir, now=now
        )
        if zst_path is None:
            return StoreActionResult(
                vendor=vendor,
                rule_name=rule.name,
                kind="sqlite_retention",
                status="refused",
                items=0,
                bytes_before=before,
                bytes_after=before,
                note=f"REFUSED (archive required before prune): {err}",
            )
        archive_path = str(zst_path)

    con = sqlite3.connect(
        str(rule.db_path),
        timeout=SQLITE_BUSY_TIMEOUT_MS / 1000.0,
        isolation_level=None,
    )
    try:
        con.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
        con.execute(f"PRAGMA foreign_keys = {'ON' if rule.use_foreign_keys else 'OFF'}")
        # Populate any TEMP table statements BEFORE acquiring the write lock so
        # slow scans don't block concurrent vendor writes, then acquire BEGIN
        # IMMEDIATE so SQLite waits for busy_timeout instead of failing
        # immediately on a DEFERRED read->write lock upgrade.
        temp_stmts: list[str] = []
        write_stmts: list[str] = []
        in_writes = False
        for stmt in rule.delete_sqls:
            upper = stmt.lstrip().upper()
            if not in_writes and (
                upper.startswith("DROP TABLE IF EXISTS TEMP.")
                or upper.startswith("CREATE TEMP TABLE")
                or upper.startswith("INSERT INTO _PRUNE_")
            ):
                temp_stmts.append(stmt)
            else:
                in_writes = True
                write_stmts.append(stmt)
        try:
            for stmt in temp_stmts:
                con.execute(stmt, {"cutoff": cutoff} if ":cutoff" in stmt else {})
            con.execute("BEGIN IMMEDIATE")
            for stmt in write_stmts:
                con.execute(stmt, {"cutoff": cutoff} if ":cutoff" in stmt else {})
            con.execute("COMMIT")
        except sqlite3.OperationalError as exc:
            try:
                con.execute("ROLLBACK")
            except sqlite3.OperationalError:
                pass
            return StoreActionResult(
                vendor=vendor,
                rule_name=rule.name,
                kind="sqlite_retention",
                status="degraded",
                items=0,
                bytes_before=before,
                bytes_after=_db_footprint_bytes(rule.db_path),
                archive_path=archive_path,
                note=f"[DEGRADED] DELETE skipped (busy/locked): {exc}",
            )
        vac_ok, vac_note = _vacuum_if_room(con, rule.db_path)
    finally:
        con.close()

    after = _db_footprint_bytes(rule.db_path)
    return StoreActionResult(
        vendor=vendor,
        rule_name=rule.name,
        kind="sqlite_retention",
        status="applied" if vac_ok else "degraded",
        items=items,
        bytes_before=before,
        bytes_after=after,
        archive_path=archive_path,
        note=f"pruned >{effective_days}d; {vac_note}",
    )


def _tree_stats(path: Path) -> tuple[float, int]:
    """Return (max_mtime, physical_bytes) across `path` and all descendants."""
    try:
        st = path.lstat()
    except OSError:
        return 0.0, 0
    max_mtime = st.st_mtime
    total_bytes = st.st_blocks * 512
    if not stat.S_ISDIR(st.st_mode):
        return max_mtime, total_bytes
    for root, dirs, files in os.walk(path):
        for name in dirs + files:
            p = os.path.join(root, name)
            try:
                cst = os.lstat(p)
                if cst.st_mtime > max_mtime:
                    max_mtime = cst.st_mtime
                total_bytes += cst.st_blocks * 512
            except OSError:
                continue
    return max_mtime, total_bytes


def _has_open_files(path: Path) -> bool:
    if shutil.which("lsof") is None:
        return False
    res = subprocess.run(
        ["lsof", "+D", str(path)],
        capture_output=True,
        text=True,
    )
    return bool(res.stdout.strip())


def _rmtree_writable(path: Path) -> None:
    def _on_err(func, p, _exc):
        try:
            os.chmod(p, os.stat(p).st_mode | stat.S_IWUSR)
            parent = os.path.dirname(p)
            if parent:
                os.chmod(parent, os.stat(parent).st_mode | stat.S_IWUSR)
        except OSError:
            pass
        func(p)

    shutil.rmtree(path, onerror=_on_err)


def _run_dir_age_prune(
    vendor: str,
    rule: DirAgePruneRule,
    *,
    snapshot_keep_days: int,
    apply: bool,
    now: float,
) -> StoreActionResult:
    if not rule.base_dir.is_dir():
        return StoreActionResult(
            vendor=vendor,
            rule_name=rule.name,
            kind="dir_age_prune",
            status="absent",
            items=0,
            bytes_before=0,
            bytes_after=0,
        )
    effective_days = snapshot_keep_days if snapshot_keep_days is not None else rule.default_keep_days
    cutoff = now - effective_days * 86400

    candidates: list[tuple[Path, int]] = []
    skipped_open = 0
    total_before = 0
    for entry in sorted(rule.base_dir.glob(rule.glob)):
        if entry.is_symlink() or not entry.is_dir():
            continue
        max_mtime, size = _tree_stats(entry)
        total_before += size
        if max_mtime < cutoff:
            candidates.append((entry, size))

    if not candidates:
        return StoreActionResult(
            vendor=vendor,
            rule_name=rule.name,
            kind="dir_age_prune",
            status="noop",
            items=0,
            bytes_before=total_before,
            bytes_after=total_before,
            note=f"0 dirs older than {effective_days}d",
        )

    reclaimable = sum(sz for _, sz in candidates)
    if not apply:
        return StoreActionResult(
            vendor=vendor,
            rule_name=rule.name,
            kind="dir_age_prune",
            status="dry-run",
            items=len(candidates),
            bytes_before=total_before,
            bytes_after=max(0, total_before - reclaimable),
            note=f"would remove {len(candidates)} dirs older than {effective_days}d",
        )

    removed = 0
    bytes_removed = 0
    parents_touched: set[Path] = set()
    for entry, size in candidates:
        if _has_open_files(entry):
            skipped_open += 1
            continue
        _rmtree_writable(entry)
        removed += 1
        bytes_removed += size
        parents_touched.add(entry.parent)

    if rule.prune_empty_parents:
        for parent in sorted(parents_touched, key=lambda p: len(p.parts), reverse=True):
            if parent == rule.base_dir or not parent.is_dir():
                continue
            try:
                if not any(parent.iterdir()):
                    parent.rmdir()
            except OSError:
                pass

    note = f"removed {removed} dirs >{effective_days}d"
    if skipped_open:
        note += f" (skipped {skipped_open} open)"
    return StoreActionResult(
        vendor=vendor,
        rule_name=rule.name,
        kind="dir_age_prune",
        status="applied" if skipped_open == 0 else "degraded",
        items=removed,
        bytes_before=total_before,
        bytes_after=max(0, total_before - bytes_removed),
        note=note,
    )


def maintain_stores(
    specs: Iterable[VendorSpec] | None = None,
    *,
    dest: Path = DEFAULT_ARCHIVE_DEST,
    keep_days: int = 30,
    snapshot_keep_days: int = 14,
    apply: bool = False,
    vendors: set[str] | None = None,
    now: float | None = None,
) -> list[StoreActionResult]:
    """Run all configured local-store maintenance rules across vendor specs."""
    active_specs = tuple(default_vendor_specs() if specs is None else specs)
    ts = time.time() if now is None else now
    results: list[StoreActionResult] = []
    for spec in active_specs:
        if vendors and spec.name not in vendors:
            continue
        for rule in spec.stores:
            if isinstance(rule, SqliteColumnCapRule):
                results.append(_run_column_cap(spec.name, rule, apply=apply))
            elif isinstance(rule, SqliteRetentionRule):
                results.append(
                    _run_sqlite_retention(
                        spec.name,
                        rule,
                        dest=dest,
                        keep_days=keep_days,
                        apply=apply,
                        now=ts,
                    )
                )
            elif isinstance(rule, DirAgePruneRule):
                results.append(
                    _run_dir_age_prune(
                        spec.name,
                        rule,
                        snapshot_keep_days=snapshot_keep_days,
                        apply=apply,
                        now=ts,
                    )
                )
    return results


__all__ = [
    "DEFAULT_ARCHIVE_DEST",
    "StoreActionResult",
    "maintain_stores",
]
