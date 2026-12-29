#!/usr/bin/env python3
"""
Loop Governance DB Retention — archive cycles older than N days and VACUUM.

Ships with the loop-governance skill, where it used to exist only as prose inside
references/db-maintenance.md. A script that lives in a document cannot be run,
tested or deployed, so it lives here and the reference points at it.

Usage:
    python3 loop-retention.py --content          # dry-run: oversize content_assets rows
    python3 loop-retention.py --content --apply  # backup, truncate to the cap, VACUUM
    python3 loop-retention.py                    # dry-run (default)
    python3 loop-retention.py --apply            # archive + delete + vacuum
    python3 loop-retention.py --days 180         # custom retention window
    python3 loop-retention.py --db /path/to.db   # non-default DB

Safety: dry-run is the default, the row-count change is ASSERTED before commit,
and the archive is written before anything is deleted.
"""
import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime

DEFAULT_DB = "~/.steadfaste-fleet/data/loop-governance.db"
TABLE = "loop_cycles"


def _load_cap_content():
    """Import cap_content/CONTENT_CAP from loop_db (repo checkout or deployed tools dir).

    One definition of the truncation rule, so the writer and this job produce
    identical bodies and a re-run is a no-op.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    for d in (os.path.join(here, "..", "..", "..", "..", "core", "governance"),
              os.path.expanduser("~/.steadfaste-fleet/tools/loop-governance")):
        if os.path.exists(os.path.join(d, "loop_db.py")):
            sys.path.insert(0, os.path.abspath(d))
            from loop_db import CONTENT_CAP, cap_content  # noqa: E402
            return CONTENT_CAP, cap_content
    raise SystemExit("COULD NOT VERIFY: loop_db.py not found (repo core/governance or deployed tools)")


BACKUP_GLOB = ".pre-content-prune-"
VACUUM_MIN_FREE_RATIO = 0.20


def prune_content(args):
    """Truncate content_assets rows over the cap. Never deletes rows."""
    import glob
    import shutil
    default_cap, cap_content = _load_cap_content()
    cap = args.cap or default_cap
    if not os.path.exists(args.db):
        print(f"COULD NOT VERIFY: DB not found: {args.db}", file=sys.stderr)
        return 3
    # How long to wait for another writer before giving up with exit 4 (tests set a short one).
    try:
        busy_ms = max(0, int(os.environ.get("LOOP_RETENTION_BUSY_MS", "")))
    except ValueError:
        busy_ms = 30000
    conn = sqlite3.connect(args.db, timeout=busy_ms / 1000)
    conn.execute(f"PRAGMA busy_timeout={busy_ms}")
    try:
        ids = [r[0] for r in conn.execute(
            "SELECT rowid FROM content_assets WHERE length(content) > ?", (cap,))]
    except sqlite3.OperationalError as e:
        print(f"COULD NOT VERIFY: {e}", file=sys.stderr)
        return 3
    size = os.path.getsize(args.db)
    print(f"content_assets: {len(ids)} row(s) over {cap} chars; DB {size} bytes")
    if not args.apply:
        print("[DRY RUN] Pass --content --apply to back up, truncate and VACUUM.")
        conn.close()
        return 0

    if ids:
        free = shutil.disk_usage(os.path.dirname(os.path.abspath(args.db))).free
        if free < size * 1.2:
            print(f"REFUSING: need {int(size * 1.2)} bytes free for the backup, have {free}.",
                  file=sys.stderr)
            return 1
        stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
        backup = f"{args.db}{BACKUP_GLOB}{stamp}"
        dst = sqlite3.connect(backup)
        conn.backup(dst)
        dst.close()
        # Keep only the newest backup, or this job becomes its own disk leak.
        for old in sorted(glob.glob(f"{args.db}{BACKUP_GLOB}*"))[:-1]:
            os.remove(old)
            print(f"Removed older backup {old}")
        print(f"Backup: {backup}")
        try:
            conn.execute("BEGIN IMMEDIATE")
            # Re-select under the write lock: the list above and the backup ran
            # unlocked, so a concurrent writer may have changed or removed rows.
            ids = [r[0] for r in conn.execute(
                "SELECT rowid FROM content_assets WHERE length(content) > ?", (cap,))]
            for rid in ids:
                row = conn.execute("SELECT content FROM content_assets WHERE rowid=?", (rid,)).fetchone()
                if row is None:
                    continue
                text = row[0]
                conn.execute("UPDATE content_assets SET content=? WHERE rowid=?",
                             (cap_content(text, len(text), cap), rid))
            left = conn.execute("SELECT COUNT(*) FROM content_assets WHERE length(content) > ?", (cap,)).fetchone()[0]
            if left:
                conn.rollback()
                print(f"REFUSING: {left} row(s) still over cap after truncation. Rolled back.", file=sys.stderr)
                return 1
            conn.commit()
        except sqlite3.OperationalError as e:
            conn.rollback()
            print(f"ABORTED (database busy or locked): {e}. Nothing changed; retry later.", file=sys.stderr)
            return 4

    pages = conn.execute("PRAGMA page_count").fetchone()[0]
    freelist = conn.execute("PRAGMA freelist_count").fetchone()[0]
    if pages and freelist / pages >= VACUUM_MIN_FREE_RATIO:
        try:
            conn.execute("VACUUM")
        except sqlite3.OperationalError as e:
            print(f"ABORTED VACUUM (database busy or locked): {e}. Rows are truncated; retry later.",
                  file=sys.stderr)
            return 4
    else:
        print(f"Skipping VACUUM: freelist {freelist}/{pages} pages is under {VACUUM_MIN_FREE_RATIO:.0%}.")
    conn.close()
    print(f"Truncated {len(ids)} row(s). DB: {size} -> {os.path.getsize(args.db)} bytes")
    return 0


def timestamp_index(cols):
    """Index of the `timestamp` column, located BY NAME.

    Never hardcode this. The table has been widened repeatedly (19 columns as of
    2026-10-22) and `timestamp` sits at index 1 only by accident of history — an
    ALTER that reorders, a rebuilt table, or a fixture with different column order
    silently makes `row[1]` a different field, and the retention script then
    reports the date range of whatever happens to be second.
    """
    try:
        return cols.index("timestamp")
    except ValueError:
        raise SystemExit(f"COULD NOT VERIFY: {TABLE} has no `timestamp` column "
                         f"(columns: {', '.join(cols)})")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Archive old loop-governance cycles")
    ap.add_argument("--apply", action="store_true", help="Actually archive and delete")
    ap.add_argument("--days", type=int, default=90, help="Retention window in days")
    ap.add_argument("--db", default=os.path.expanduser(DEFAULT_DB), help="Path to the DB")
    ap.add_argument("--content", action="store_true",
                    help="Truncate oversize content_assets rows instead of archiving cycles")
    ap.add_argument("--cap", type=int, default=0, help="Override the content cap (chars)")
    args = ap.parse_args(argv)
    if args.content:
        return prune_content(args)

    if not os.path.exists(args.db):
        print(f"COULD NOT VERIFY: DB not found: {args.db}", file=sys.stderr)
        return 3

    conn = sqlite3.connect(args.db)
    cur = conn.cursor()

    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (TABLE,))
    if not cur.fetchone():
        print(f"Table '{TABLE}' not found — nothing to do.")
        conn.close()
        return 0

    cols = [c[1] for c in cur.execute(f"PRAGMA table_info({TABLE})").fetchall()]
    ts = timestamp_index(cols)

    cutoff = f"-{args.days} days"
    old_count = cur.execute(
        f"SELECT COUNT(*) FROM {TABLE} WHERE timestamp < datetime('now', ?)", (cutoff,)
    ).fetchone()[0]

    total_before = cur.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0]
    db_before = os.path.getsize(args.db)

    if old_count == 0:
        print(f"No cycles older than {args.days} days. DB is clean.")
        if args.apply:
            cur.execute("VACUUM")
            conn.commit()
            print(f"Vacuumed: {db_before} → {os.path.getsize(args.db)} bytes")
        conn.close()
        return 0

    old_rows = cur.execute(
        f"SELECT * FROM {TABLE} WHERE timestamp < datetime('now', ?)", (cutoff,)
    ).fetchall()
    archive = [dict(zip(cols, row)) for row in old_rows]
    min_ts = min(r[ts] for r in old_rows)
    max_ts = max(r[ts] for r in old_rows)

    if not args.apply:
        print(f"[DRY RUN] Would archive {old_count} cycles older than {args.days} days:")
        print(f"  Date range: {min_ts} → {max_ts}")
        print(f"  DB size: {db_before} bytes")
        print(f"  Remaining after cleanup: ~{total_before - old_count} cycles")
        print("Pass --apply to execute.")
        conn.close()
        return 0

    archive_path = os.path.expanduser(
        f"~/.steadfaste-fleet/data/loop-cycles-archive-{datetime.now().strftime('%Y%m%d')}.json"
    )
    # The archive is written BEFORE anything is deleted, so it must not be able to
    # fail on a missing directory: a host whose data/ dir was never created would
    # otherwise abort here, and an abort that happens after the DELETE would lose
    # rows with no archive. Create the dir, then write, then delete.
    parent = os.path.dirname(archive_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(archive_path, "w") as f:
        json.dump(archive, f, indent=2, default=str)

    cur.execute(f"DELETE FROM {TABLE} WHERE timestamp < datetime('now', ?)", (cutoff,))
    total_after = cur.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0]
    expected = total_before - old_count
    if total_after != expected:
        conn.rollback()
        conn.close()
        print(f"REFUSING: count mismatch — deleted {total_before - total_after}, "
              f"expected {old_count}. Rolled back.", file=sys.stderr)
        return 1
    conn.commit()

    cur.execute("VACUUM")
    conn.commit()
    db_after = os.path.getsize(args.db)

    print(f"Archived {old_count} cycles → {archive_path}")
    print(f"Deleted {old_count} rows from {TABLE}")
    print(f"DB: {db_before} → {db_after} bytes (freed {db_before - db_after} bytes)")
    print("Retention complete.")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
