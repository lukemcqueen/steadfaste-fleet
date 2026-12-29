"""content_assets must not grow without bound (9 GB by 2026-12-17).

Covers the writer cap (core/governance/loop_db.py) and the retention job's
--content mode, with negative controls so each check is shown able to fail.
"""
import glob
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "core" / "governance"))
import loop_db  # noqa: E402
from loop_db import CONTENT_CAP, LoopDB, cap_content  # noqa: E402

SCRIPT = REPO / "skills/devops/loop-governance/scripts/loop-retention.py"


def test_small_content_is_untouched():
    assert cap_content("abc") == "abc"


def test_cap_includes_marker_and_is_idempotent():
    big = "x" * (CONTENT_CAP * 3)
    once = cap_content(big)
    assert len(once) <= CONTENT_CAP
    assert str(len(big)) in once  # original size is recorded
    assert cap_content(once) == once  # re-run is a no-op (weekly job relies on it)


def test_cap_negative_control():
    big = "x" * (CONTENT_CAP * 3)
    assert len(cap_content(big, cap=10**9)) == len(big)  # a huge cap really stores it all


def test_writer_caps_but_keeps_full_text_hash(tmp_path):
    db = LoopDB(str(tmp_path / "l.db"))
    text = "y" * (CONTENT_CAP * 2)
    db.log_cycle_with_content("t", 1, "", text, "", 5, 5, 5, 5, False, "CONTINUE")
    h = loop_db.content_hash(text)
    stored = db.get_content(h)
    assert stored is not None and len(stored) <= CONTENT_CAP
    db.close()


def test_secret_straddling_the_cut_is_not_stored(tmp_path):
    db = LoopDB(str(tmp_path / "l.db"))
    secret = "LEAK" * 8  # built at runtime: a fake credential, not a literal
    text = "x" * (CONTENT_CAP - 110) + f' api_key = "{secret}" ' + "z" * CONTENT_CAP
    db.log_cycle_with_content("t", 1, "", text, "", 5, 5, 5, 5, False, "CONTINUE")
    stored = db.get_content(loop_db.content_hash(text))
    assert "LEAK" not in stored
    db.close()


def _mk(tmp_path, n_big=3):
    p = tmp_path / "l.db"
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE content_assets (hash TEXT PRIMARY KEY, content TEXT NOT NULL, type TEXT NOT NULL, created TEXT NOT NULL DEFAULT (datetime('now')))")
    c.execute("INSERT INTO content_assets (hash,content,type) VALUES ('small','tiny','code')")
    for i in range(n_big):
        c.execute("INSERT INTO content_assets (hash,content,type) VALUES (?,?, 'code')", (f"big{i}", "q" * 500_000))
    c.commit()
    c.close()
    return p


def _run(p, *a):
    return subprocess.run([sys.executable, str(SCRIPT), "--content", "--db", str(p), *a],
                          capture_output=True, text=True)


def test_dry_run_changes_nothing(tmp_path):
    p = _mk(tmp_path)
    r = _run(p)
    assert r.returncode == 0 and "3 row(s) over" in r.stdout
    c = sqlite3.connect(p)
    assert c.execute("select max(length(content)) from content_assets").fetchone()[0] == 500_000


def test_apply_truncates_keeps_rows_and_hashes_and_is_idempotent(tmp_path):
    p = _mk(tmp_path)
    r = _run(p, "--apply")
    assert r.returncode == 0, r.stderr
    c = sqlite3.connect(p)
    assert c.execute("select count(*) from content_assets").fetchone()[0] == 4
    assert c.execute("select max(length(content)) from content_assets").fetchone()[0] <= CONTENT_CAP
    assert c.execute("select content from content_assets where hash='small'").fetchone()[0] == "tiny"
    before = c.execute("select hash,content from content_assets order by hash").fetchall()
    assert len(glob.glob(f"{p}.pre-content-prune-*")) == 1
    r2 = _run(p, "--apply")  # second run: nothing qualifies, no new backup, same bodies
    assert "0 row(s) over" in r2.stdout
    assert len(glob.glob(f"{p}.pre-content-prune-*")) == 1
    assert sqlite3.connect(p).execute("select hash,content from content_assets order by hash").fetchall() == before


def test_backup_is_pruned_to_one(tmp_path):
    p = _mk(tmp_path)
    Path(f"{p}.pre-content-prune-19990101T000000").write_text("old")
    assert _run(p, "--apply").returncode == 0
    names = glob.glob(f"{p}.pre-content-prune-*")
    assert len(names) == 1 and "19990101" not in names[0]


@pytest.mark.parametrize("value", ["30s", ""])
def test_an_unusable_wait_setting_falls_back_instead_of_stopping_retention(tmp_path, value):
    r = subprocess.run([sys.executable, str(SCRIPT), "--content", "--apply", "--db", str(_mk(tmp_path))],
                       env={**os.environ, "LOOP_RETENTION_BUSY_MS": value}, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_locked_db_aborts_loudly_and_changes_nothing(tmp_path):
    p = _mk(tmp_path)
    holder = sqlite3.connect(p, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    r = subprocess.run([sys.executable, str(SCRIPT), "--content", "--apply", "--db", str(p)],
                       env={**os.environ, "LOOP_RETENTION_BUSY_MS": "200"}, capture_output=True, text=True)
    holder.execute("ROLLBACK")
    assert r.returncode == 4 and "busy or locked" in r.stderr
    assert sqlite3.connect(p).execute("select max(length(content)) from content_assets").fetchone()[0] == 500_000
