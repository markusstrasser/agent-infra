"""Tests for unified vendor registry and heterogeneous store maintenance."""

from __future__ import annotations

import os
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agentlogs import stores, vendors


def _seed_codex_state5(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    con.execute(
        "CREATE TABLE threads ("
        "id TEXT PRIMARY KEY, title TEXT, first_user_message TEXT, preview TEXT)"
    )
    big = "x" * 25_000
    con.execute("INSERT INTO threads VALUES ('big', ?, ?, ?)", (big, big, big))
    con.execute("INSERT INTO threads VALUES ('small', 'hi', 'hi', 'hi')")
    con.commit()
    con.close()


def _seed_codex_thread_history(db_path: Path, now_s: float) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    old_ms = int((now_s - 45 * 86400) * 1000)
    new_ms = int((now_s - 5 * 86400) * 1000)
    con = sqlite3.connect(db_path)
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(
        """
        CREATE TABLE thread_turns (
            thread_id TEXT NOT NULL, turn_id TEXT NOT NULL,
            rollout_ordinal INTEGER NOT NULL, status TEXT NOT NULL,
            started_at INTEGER, PRIMARY KEY (thread_id, turn_id)
        );
        CREATE TABLE thread_items (
            thread_id TEXT NOT NULL, turn_id TEXT NOT NULL,
            item_id TEXT NOT NULL, rollout_ordinal INTEGER NOT NULL,
            created_at_ms INTEGER NOT NULL, item_json TEXT NOT NULL
        );
        CREATE TABLE thread_history_projection_state (
            thread_id TEXT PRIMARY KEY,
            next_rollout_byte_offset INTEGER NOT NULL,
            next_rollout_ordinal INTEGER NOT NULL
        );
        CREATE TABLE thread_realtime_items (
            thread_id TEXT NOT NULL, item_id TEXT NOT NULL,
            rollout_ordinal INTEGER NOT NULL, created_at_ms INTEGER NOT NULL,
            item_type TEXT NOT NULL, item_json TEXT NOT NULL,
            PRIMARY KEY (thread_id, item_id)
        );
        """
    )
    payload = '{"out":"' + ("a" * 50_000) + '"}'
    for tid, ts in (("old-thread", old_ms), ("new-thread", new_ms)):
        con.execute("INSERT INTO thread_turns VALUES (?, 't1', 0, 'done', ?)", (tid, ts // 1000))
        con.execute("INSERT INTO thread_items VALUES (?, 't1', 'i1', 0, ?, ?)", (tid, ts, payload))
        con.execute("INSERT INTO thread_history_projection_state VALUES (?, 100, 1)", (tid,))
        con.execute("INSERT INTO thread_realtime_items VALUES (?, 'r1', 0, ?, 'evt', '{}')", (tid, ts))
    con.commit()
    con.close()


def _seed_opencode_db(db_path: Path, now_s: float) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    old_ms = int((now_s - 45 * 86400) * 1000)
    new_ms = int((now_s - 3 * 86400) * 1000)
    con = sqlite3.connect(db_path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.executescript(
        """
        CREATE TABLE project (id TEXT PRIMARY KEY, worktree TEXT NOT NULL);
        CREATE TABLE session (
            id TEXT PRIMARY KEY, project_id TEXT NOT NULL, time_updated INTEGER NOT NULL
        );
        CREATE TABLE message (
            id TEXT PRIMARY KEY, session_id TEXT NOT NULL, data TEXT NOT NULL DEFAULT '',
            FOREIGN KEY (session_id) REFERENCES session(id) ON DELETE CASCADE
        );
        CREATE TABLE part (
            id TEXT PRIMARY KEY, message_id TEXT NOT NULL, session_id TEXT NOT NULL,
            data TEXT NOT NULL,
            FOREIGN KEY (message_id) REFERENCES message(id) ON DELETE CASCADE
        );
        CREATE TABLE session_v2 (
            id TEXT PRIMARY KEY, project_id TEXT NOT NULL, parent_id TEXT,
            time_updated INTEGER NOT NULL
        );
        CREATE TABLE session_message (
            id TEXT PRIMARY KEY, session_id TEXT NOT NULL, data TEXT NOT NULL,
            FOREIGN KEY (session_id) REFERENCES session_v2(id) ON DELETE CASCADE
        );
        CREATE TABLE session_part (
            message_id TEXT NOT NULL, session_id TEXT NOT NULL, ordinal INTEGER NOT NULL,
            data TEXT NOT NULL, PRIMARY KEY (message_id, ordinal),
            FOREIGN KEY (message_id) REFERENCES session_message(id) ON DELETE CASCADE,
            FOREIGN KEY (session_id) REFERENCES session_v2(id) ON DELETE CASCADE
        );
        CREATE TABLE blob (hash TEXT PRIMARY KEY, data BLOB NOT NULL);
        CREATE TABLE blob_ref (
            session_id TEXT NOT NULL, message_id TEXT NOT NULL, hash TEXT NOT NULL,
            PRIMARY KEY (session_id, message_id, hash),
            FOREIGN KEY (session_id) REFERENCES session_v2(id) ON DELETE CASCADE,
            FOREIGN KEY (hash) REFERENCES blob(hash) ON DELETE CASCADE
        );
        """
    )
    con.execute("INSERT INTO project VALUES ('p1', '/repo')")
    con.execute("INSERT INTO session VALUES ('leg-old', 'p1', ?)", (old_ms,))
    con.execute("INSERT INTO message (id, session_id) VALUES ('lm1', 'leg-old')")

    # Old standalone session (should be pruned)
    con.execute("INSERT INTO session_v2 VALUES ('old-sess', 'p1', NULL, ?)", (old_ms,))
    con.execute("INSERT INTO session_message VALUES ('m-old', 'old-sess', ?)", ("b" * 50_000,))
    con.execute("INSERT INTO session_part VALUES ('m-old', 'old-sess', 0, ?)", ("p" * 20_000,))
    con.execute("INSERT INTO blob VALUES ('h-old', X'deadbeef')")
    con.execute("INSERT INTO blob_ref VALUES ('old-sess', 'm-old', 'h-old')")

    # Old parent of a RECENT child session (MUST be preserved!)
    con.execute("INSERT INTO session_v2 VALUES ('old-parent', 'p1', NULL, ?)", (old_ms,))
    con.execute("INSERT INTO session_v2 VALUES ('new-child', 'p1', 'old-parent', ?)", (new_ms,))
    con.execute("INSERT INTO session_message VALUES ('m-new', 'new-child', 'recent')")
    con.execute("INSERT INTO blob VALUES ('h-new', X'cafebabe')")
    con.execute("INSERT INTO blob_ref VALUES ('new-child', 'm-new', 'h-new')")
    con.commit()
    con.close()


def test_codex_column_cap_and_thread_history_prune(tmp_path: Path):
    now = 1_800_000_000.0
    codex_dir = tmp_path / ".codex"
    _seed_codex_state5(codex_dir / "state_5.sqlite")
    _seed_codex_thread_history(codex_dir / "thread_history_1.sqlite", now)

    specs = vendors.default_vendor_specs(codex_dir=codex_dir, opencode_dir=tmp_path / "none")

    # Dry run does not mutate
    dry = stores.maintain_stores(specs, dest=tmp_path / "arch", apply=False, vendors={"codex"}, now=now)
    assert [r.status for r in dry] == ["dry-run", "dry-run"]
    assert [r.items for r in dry] == [1, 1]
    # Dry-run reports what the apply would free. Until 2026-12-01 both SQLite
    # branches returned bytes_after=before, so every dry-run said "save 0 MB".
    cap_est, history_est = (r.bytes_saved for r in dry)
    assert cap_est >= 3 * 15_000  # three 25k columns capped to 10k
    assert history_est >= 50_000  # the old thread's 50k item_json

    # Apply trims columns and prunes old thread across all 4 tables
    applied = stores.maintain_stores(specs, dest=tmp_path / "arch", apply=True, vendors={"codex"}, now=now)
    assert all(r.status == "applied" for r in applied)

    c5 = sqlite3.connect(codex_dir / "state_5.sqlite")
    assert c5.execute("SELECT LENGTH(title) FROM threads WHERE id='big'").fetchone()[0] == 10_000
    assert c5.execute("SELECT title FROM threads WHERE id='small'").fetchone()[0] == "hi"
    c5.close()

    ch = sqlite3.connect(codex_dir / "thread_history_1.sqlite")
    assert ch.execute("SELECT thread_id FROM thread_items").fetchall() == [("new-thread",)]
    assert ch.execute("SELECT thread_id FROM thread_turns").fetchall() == [("new-thread",)]
    assert ch.execute("SELECT thread_id FROM thread_history_projection_state").fetchall() == [("new-thread",)]
    assert ch.execute("SELECT thread_id FROM thread_realtime_items").fetchall() == [("new-thread",)]
    ch.close()


def test_opencode_archive_before_prune_fails_closed_when_unmounted(tmp_path: Path):
    now = 1_800_000_000.0
    oc_dir = tmp_path / "opencode"
    _seed_opencode_db(oc_dir / "opencode.db", now)
    specs = vendors.default_vendor_specs(codex_dir=tmp_path / "none", opencode_dir=oc_dir)

    res = stores.maintain_stores(
        specs,
        dest=Path("/Volumes/NONEXISTENT_AGENTLOGS_TEST_VOL/archive"),
        apply=True,
        vendors={"opencode"},
        now=now,
    )
    db_res = next(r for r in res if r.rule_name == "opencode:opencode.db.prune")
    assert db_res.status == "refused"
    assert "not mounted" in db_res.note

    # Positive control: ZERO rows deleted when archive mount is missing
    con = sqlite3.connect(oc_dir / "opencode.db")
    assert con.execute("SELECT COUNT(*) FROM session_v2").fetchone()[0] == 3
    con.close()


def test_opencode_dry_run_estimates_pruned_payload(tmp_path: Path):
    now = 1_800_000_000.0
    oc_dir = tmp_path / "opencode"
    _seed_opencode_db(oc_dir / "opencode.db", now)
    specs = vendors.default_vendor_specs(codex_dir=tmp_path / "none", opencode_dir=oc_dir)

    res = stores.maintain_stores(specs, dest=tmp_path / "arch", apply=False, vendors={"opencode"}, now=now)
    db_res = next(r for r in res if r.rule_name == "opencode:opencode.db.prune")

    assert db_res.status == "dry-run"
    # old-sess only: 50,000-byte message + 20,000-byte part + its 4-byte blob.
    # old-parent survives (recent child), so h-new and 'recent' are not counted.
    assert db_res.bytes_saved == 70_004


def test_opencode_archive_then_prune_and_dir_age_prune(tmp_path: Path):
    now = 1_800_000_000.0
    oc_dir = tmp_path / "opencode"
    arch_dir = tmp_path / "archive"
    arch_dir.mkdir()
    _seed_opencode_db(oc_dir / "opencode.db", now)

    # Seed snapshot dirs: one truly old (with a read-only git pack object),
    # one with old top dir but freshly modified child file (MUST survive!).
    old_snap = oc_dir / "snapshot" / "projA" / "snap_old"
    old_snap.mkdir(parents=True)
    ro_file = old_snap / "pack.idx"
    ro_file.write_bytes(b"z" * 16_384)
    old_ts = now - 25 * 86400
    os.utime(ro_file, (old_ts, old_ts))
    os.chmod(ro_file, stat.S_IRUSR)
    os.utime(old_snap, (old_ts, old_ts))

    fresh_snap = oc_dir / "snapshot" / "projB" / "snap_active"
    fresh_snap.mkdir(parents=True)
    child = fresh_snap / "HEAD"
    child.write_text("ref: refs/heads/main\n")
    os.utime(fresh_snap, (old_ts, old_ts))  # old dir mtime, but child is fresh!
    os.utime(child, (now - 2 * 86400, now - 2 * 86400))

    specs = vendors.default_vendor_specs(codex_dir=tmp_path / "none", opencode_dir=oc_dir)
    res = stores.maintain_stores(specs, dest=arch_dir, apply=True, vendors={"opencode"}, now=now)
    by_name = {r.rule_name: r for r in res}

    db_res = by_name["opencode:opencode.db.prune"]
    assert db_res.status == "applied"
    assert db_res.archive_path is not None
    zst = Path(db_res.archive_path)
    assert zst.exists() and zst.suffix == ".zst"

    # Verify archived .db.zst still holds the pruned session!
    restored = tmp_path / "restored.db"
    subprocess.run(["zstd", "-d", "-q", str(zst), "-o", str(restored)], check=True)
    rcon = sqlite3.connect(restored)
    assert rcon.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert {r[0] for r in rcon.execute("SELECT id FROM session_v2")} == {
        "old-sess",
        "old-parent",
        "new-child",
    }
    rcon.close()

    # Verify live DB pruned old-sess + leg-old + h-old, kept old-parent + new-child + h-new
    lcon = sqlite3.connect(oc_dir / "opencode.db")
    assert {r[0] for r in lcon.execute("SELECT id FROM session_v2")} == {"old-parent", "new-child"}
    assert lcon.execute("SELECT COUNT(*) FROM session").fetchone()[0] == 0
    assert {r[0] for r in lcon.execute("SELECT id FROM session_message")} == {"m-new"}
    assert {r[0] for r in lcon.execute("SELECT hash FROM blob")} == {"h-new"}
    lcon.close()

    # Verify snapshot dir prune removed old_snap + empty projA, kept fresh_snap
    snap_res = by_name["opencode:snapshot_dirs.prune"]
    assert snap_res.status == "applied"
    assert snap_res.items == 1
    assert not old_snap.exists()
    assert not (oc_dir / "snapshot" / "projA").exists()
    assert fresh_snap.exists()


def test_single_vendor_registry_has_no_consumer_drift():
    """archive_raw_logs and compress_archive must load from agentlogs.vendors."""
    scripts_dir = str(Path(__file__).resolve().parents[2] / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import archive_raw_logs
    import compress_archive

    assert archive_raw_logs.VENDORS == vendors.raw_log_vendors()
    assert compress_archive.VENDORS == vendors.archive_vendor_names()
    assert set(vendors.role_tracked_vendors()) == {"claude", "codex", "cursor", "agy"}


def test_sqlite_retention_truncates_wal_and_waits_for_concurrent_writer(tmp_path: Path):
    """Positive control for BEGIN IMMEDIATE + post-VACUUM wal_checkpoint(TRUNCATE).

    Under default DEFERRED transactions, a concurrent writer holding a brief lock
    triggers instant SQLITE_BUSY on read->write upgrade instead of waiting for
    busy_timeout, and VACUUM in WAL mode leaves a full-DB-sized -wal until
    checkpointed.
    """
    import threading

    now = 1_800_000_000.0
    codex_dir = tmp_path / ".codex"
    db_path = codex_dir / "thread_history_1.sqlite"
    _seed_codex_thread_history(db_path, now)
    specs = vendors.default_vendor_specs(codex_dir=codex_dir, opencode_dir=tmp_path / "none")

    lock_acquired = threading.Event()

    def _brief_writer():
        w = sqlite3.connect(db_path, isolation_level=None)
        w.execute("BEGIN IMMEDIATE")
        lock_acquired.set()
        time.sleep(0.35)
        w.execute("COMMIT")
        w.close()

    t = threading.Thread(target=_brief_writer)
    t.start()
    lock_acquired.wait(timeout=5.0)
    try:
        res = stores.maintain_stores(
            specs, dest=tmp_path / "arch", apply=True, vendors={"codex"}, now=now
        )
    finally:
        t.join(timeout=5.0)

    th_res = next(r for r in res if r.rule_name == "codex:thread_history_1.prune")
    assert th_res.status == "applied", th_res.note
    assert th_res.bytes_after < th_res.bytes_before
    wal = Path(f"{db_path}-wal")
    assert not wal.exists() or wal.stat().st_size == 0


def test_codex_jsonl_zst_discovery_index_check_and_no_double_compress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Positive control: Codex .jsonl.zst indexed under pre-compression .jsonl archives cleanly.

    Unindexed .jsonl.zst and temp files stay untouched, and compress_archive skips .zst files
    so archived Codex rollouts are never double-compressed with APFS LZFSE.
    """
    scripts_dir = str(Path(__file__).resolve().parents[2] / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import archive_raw_logs
    import compress_archive

    sessions = tmp_path / ".codex" / "sessions" / "2026" / "11" / "03"
    sessions.mkdir(parents=True)
    dest = tmp_path / "archive"
    dest.mkdir()

    indexed_zst = sessions / "rollout-indexed.jsonl.zst"
    hist_zst = sessions / "rollout-history.jsonl.zst"
    unindexed_zst = sessions / "rollout-unindexed.jsonl.zst"
    indexed_jsonl = sessions / "rollout-plain.jsonl"
    temp_file = sessions / "rollout-temp.jsonl.tmp"
    fresh_zst = sessions / "rollout-fresh.jsonl.zst"

    payload_zst = b"\x28\xb5\x2f\xfd" + (b"z" * 16_384)
    payload_jsonl = b'{"type":"session_meta"}\n' * 600
    for path, data in (
        (indexed_zst, payload_zst),
        (hist_zst, payload_zst),
        (unindexed_zst, payload_zst),
        (indexed_jsonl, payload_jsonl),
        (temp_file, b"partial"),
        (fresh_zst, payload_zst),
    ):
        path.write_bytes(data)

    old_ts = time.time() - 30 * 86400
    for path in (indexed_zst, hist_zst, unindexed_zst, indexed_jsonl, temp_file):
        os.utime(path, (old_ts, old_ts))

    # Pre-compression .jsonl paths recorded in live agentlogs.db and dest/history.db.
    live_db = tmp_path / "agentlogs.db"
    for db, paths in (
        (
            live_db,
            [
                str(indexed_zst).removesuffix(".zst"),
                str(indexed_jsonl),
                str(fresh_zst).removesuffix(".zst"),
            ],
        ),
        (dest / "history.db", [str(hist_zst).removesuffix(".zst")]),
    ):
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE sources (path TEXT NOT NULL UNIQUE)")
        con.executemany("INSERT INTO sources VALUES (?)", [(p,) for p in paths])
        con.commit()
        con.close()

    specs = vendors.default_vendor_specs(codex_dir=tmp_path / ".codex")
    codex_spec = next(s for s in specs if s.name == "codex")
    assert codex_spec.raw_log is not None
    assert "**/*.jsonl.zst" in codex_spec.raw_log.globs

    monkeypatch.setattr(
        archive_raw_logs,
        "VENDORS",
        {"codex": (codex_spec.raw_log.base_dir, codex_spec.raw_log.globs)},
    )

    rc = archive_raw_logs.main(
        ["--vendor", "codex", "--dest", str(dest), "--db", str(live_db), "--apply"]
    )
    assert rc == 0

    # Indexed .jsonl.zst (from live DB and history DB) and .jsonl moved cleanly.
    archived_indexed_zst = dest / "codex" / "2026" / "11" / "03" / indexed_zst.name
    archived_hist_zst = dest / "codex" / "2026" / "11" / "03" / hist_zst.name
    archived_jsonl = dest / "codex" / "2026" / "11" / "03" / indexed_jsonl.name
    assert not indexed_zst.exists() and archived_indexed_zst.read_bytes() == payload_zst
    assert not hist_zst.exists() and archived_hist_zst.read_bytes() == payload_zst
    assert not indexed_jsonl.exists() and archived_jsonl.read_bytes() == payload_jsonl

    # Unindexed .jsonl.zst, temp file, and fresh (<14d) file remain untouched.
    assert unindexed_zst.exists()
    assert not (dest / "codex" / "2026" / "11" / "03" / unindexed_zst.name).exists()
    assert temp_file.exists()
    assert fresh_zst.exists()

    # compress_archive selects plain .jsonl but skips .jsonl.zst (no double-compression).
    todo, stray = compress_archive.collect_uncompressed(dest, ("codex",))
    assert stray == 0
    assert todo == [archived_jsonl]

    # Manifest restore brings back archived .jsonl.zst byte-exact.
    rc_restore = archive_raw_logs.main(
        ["--vendor", "codex", "--dest", str(dest), "--restore", "--apply"]
    )
    assert rc_restore == 0
    assert indexed_zst.read_bytes() == payload_zst
    assert hist_zst.read_bytes() == payload_zst


