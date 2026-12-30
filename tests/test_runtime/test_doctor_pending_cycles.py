"""Regression test: doctor PENDING-cycle check must accept planning-state locks.

Bug (2026-08-08): begin_change with a plan writes the lock with
status="planning" (loop-gov-mcp.py). The doctor's leak check only counted
locks with status=="executing" as active, so EVERY planned task's PENDING
cycle was misreported as a LEAK (FAIL) even while the task held its lock —
the doctor blocked pushes mid-task.

Fix: lock EXISTENCE is the active signal (end_change unlinks it on
release); any non-terminal status (completed/cancelled excluded) counts.

This test reproduces the exact scenario hermetically: a temp FLEET_DEPLOY_HOME
with a PENDING cycle whose task holds a planning-state lock. The check
must classify it as INFO (active task), never FAIL (leak).
"""

import json
import os
import sqlite3
import sys
import tempfile
import importlib
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

# ── Point at hermetic homes BEFORE importing the doctor module ──
# The env must be set before config.py resolves FLEET_DEPLOY_HOME (import time),
# but writing os.environ at MODULE LEVEL leaked into every later test in the
# session: pytest imports all modules during collection, so the temp home stayed
# set for unrelated tests (fleet_bus_bridge's _SCRIPTS_DIR, purge's STATE_DIR).
# Set + reload inside a MODULE fixture instead, and restore at teardown.
_TMP = tempfile.mkdtemp(prefix="doctor-pending-test-")
_SAVED_ENV = {k: os.environ.get(k) for k in ("FLEET_DEPLOY_HOME", "HERMES_HOME")}

# Ensure the repo's doctor module is importable
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ops" / "scripts" / "manage"))

from fleet_doctor.results import Results  # noqa: E402  (env-independent)


def _resolve_doctor():
    """Reload config + checks under the CURRENT env (a fresh resolve each time)."""
    import fleet_doctor.config as _cfg
    importlib.reload(_cfg)
    from fleet_doctor import checks as _checks
    importlib.reload(_checks)
    return _checks


@pytest.fixture(scope="module", autouse=True)
def _hermetic_doctor():
    """Point the doctor at a temp home for THIS module, restore afterwards.

    The doctor resolves FLEET_DEPLOY_HOME at module import time (config.py). If
    another collected test imported the doctor first, the cached module holds
    the REAL home — this test's env override would silently not apply, and a
    live session lock (e.g. an active governance cycle) would leak into the
    hermetic assertion. Force a fresh resolve after setting the env vars, and
    re-resolve under the RESTORED env at teardown so later modules do not see
    a temp-home doctor (2026-08-24 full-suite isolation bug; 2026-11-13
    module-level leak fixed here).
    """
    global checks
    os.environ["FLEET_DEPLOY_HOME"] = _TMP
    os.environ["HERMES_HOME"] = os.path.join(_TMP, "hermes")
    checks = _resolve_doctor()
    yield
    for _k, _v in _SAVED_ENV.items():
        if _v is None:
            os.environ.pop(_k, None)
        else:
            os.environ[_k] = _v
    _resolve_doctor()  # put a clean-env doctor back in sys.modules


@pytest.fixture()
def seeded_home():
    """Create a PENDING cycle + planning-state lock for the same task."""
    state_dir = Path(_TMP) / "state"
    data_dir = Path(_TMP) / "data"
    state_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)

    db = data_dir / "loop-governance.db"
    conn = sqlite3.connect(str(db))
    conn.execute(
        """CREATE TABLE IF NOT EXISTS loop_cycles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT, task_id TEXT, cycle_num INTEGER,
            spec_hash TEXT, code_hash TEXT, test_output_hash TEXT,
            completeness REAL, quality REAL, progress REAL, composite REAL,
            no_progress INTEGER, decision TEXT, user_overrode INTEGER,
            outcome_note TEXT, schema_version INTEGER, model_name TEXT,
            session_id TEXT)"""
    )
    conn.execute(
        "INSERT INTO loop_cycles (task_id, cycle_num, decision, timestamp) "
        "VALUES ('planned-task-xyz', 1, 'PENDING', ?)",
        (datetime.now().isoformat(),),
    )
    conn.commit()
    conn.close()

    # planning-state lock for the SAME task (what begin_change writes with a plan)
    lock = {
        "task_id": "planned-task-xyz",
        "status": "planning",
        "session_id": "cron_test_123",
        "heartbeat_at": "2026-08-08T04:00:00",
        "ttl_seconds": 3600,
    }
    (state_dir / ".governance-test_123.json").write_text(json.dumps(lock))
    yield


def _find_result(res, name):
    for r in res.checks:
        if r.get("name") == name:
            return r
    return None


def test_planning_lock_is_active_not_leak(seeded_home):
    """A PENDING cycle with a live planning-state lock must be INFO, not FAIL."""
    res = Results()
    checks.check_governance(res)

    entry = _find_result(res, "PENDING cycles")
    assert entry is not None, "PENDING cycles check did not run"
    assert entry["status"] != "FAIL", (
        f"planning-state lock misclassified as leak: {entry}"
    )
    assert entry["status"] == "INFO", (
        f"expected INFO for active planning lock, got {entry['status']}: {entry}"
    )
    assert "active-task" in entry["detail"].lower() or "lock held" in entry["detail"].lower()


def test_terminal_lock_is_leak(seeded_home):
    """A PENDING cycle with NO lock at all is a genuine leak (FAIL preserved)."""
    # Remove the lock — the PENDING cycle now has no active task
    (Path(_TMP) / "state" / ".governance-test_123.json").unlink()

    res = Results()
    checks.check_governance(res)

    entry = _find_result(res, "PENDING cycles")
    assert entry is not None
    assert entry["status"] == "FAIL", (
        f"unlocked PENDING cycle must stay FAIL, got {entry['status']}: {entry}"
    )


def test_completed_lock_is_leak(seeded_home):
    """A PENDING cycle whose lock is in a terminal state is a leak (FAIL)."""
    # Rewrite the lock with a terminal status — task is done, cycle unscored
    lock = {
        "task_id": "planned-task-xyz",
        "status": "completed",
        "session_id": "cron_test_123",
        "heartbeat_at": "2026-08-08T04:00:00",
        "ttl_seconds": 3600,
    }
    (Path(_TMP) / "state" / ".governance-test_123.json").write_text(json.dumps(lock))

    res = Results()
    checks.check_governance(res)

    entry = _find_result(res, "PENDING cycles")
    assert entry is not None
    assert entry["status"] == "FAIL", (
        f"terminal-state lock must be a leak, got {entry['status']}: {entry}"
    )


# ── Repo scoping (operator 2026-12-22): a push is blocked only by unscored
# cycles WITHIN THE REPO being pushed, never by another repo's. ──────────────

@pytest.fixture()
def repo_scoped_home(monkeypatch):
    """Fresh DB with the repo_slug column, no locks, current repo = 'this-repo'."""
    state_dir = Path(_TMP) / "state"
    data_dir = Path(_TMP) / "data"
    state_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    for lf in state_dir.glob(".governance-*.json"):
        lf.unlink()
    conn = sqlite3.connect(str(data_dir / "loop-governance.db"))
    conn.execute("DROP TABLE IF EXISTS loop_cycles")
    conn.execute(
        """CREATE TABLE loop_cycles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT, task_id TEXT, cycle_num INTEGER,
            decision TEXT, user_overrode INTEGER, outcome_note TEXT,
            session_id TEXT, repo_slug TEXT)"""
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("FLEET_DOCTOR_REPO_SLUG", "this-repo")

    def add(task_id, repo_slug, timestamp=None):
        c = sqlite3.connect(str(data_dir / "loop-governance.db"))
        c.execute(
            "INSERT INTO loop_cycles (task_id, cycle_num, decision, timestamp, session_id, repo_slug) "
            "VALUES (?, 1, 'PENDING', ?, 'sess_x', ?)",
            (task_id, timestamp or datetime.now().isoformat(), repo_slug),
        )
        c.commit()
        c.close()

    return add


def test_other_repos_leaked_cycle_does_not_block(repo_scoped_home):
    repo_scoped_home("e14-recipes", "other-repo")
    res = Results()
    checks.check_governance(res)
    assert _find_result(res, "PENDING cycles")["status"] == "PASS"
    other = _find_result(res, "PENDING cycles (other repos)")
    assert other is not None and other["status"] == "WARN"
    assert "other-repo" in other["detail"]
    assert not [c for c in res.checks if c["status"] == "FAIL" and c["name"].startswith("PENDING")]


def test_this_repos_leaked_cycle_still_blocks(repo_scoped_home):
    repo_scoped_home("mine-unscored", "this-repo")
    res = Results()
    checks.check_governance(res)
    assert _find_result(res, "PENDING cycles")["status"] == "FAIL"


def test_unattributed_cycle_fails_closed(repo_scoped_home):
    repo_scoped_home("legacy-row", None)
    res = Results()
    checks.check_governance(res)
    assert _find_result(res, "PENDING cycles")["status"] == "FAIL"


def test_both_repos_leaks_block_only_on_this_repos(repo_scoped_home):
    repo_scoped_home("e14-recipes", "other-repo")
    repo_scoped_home("mine-unscored", "this-repo")
    res = Results()
    checks.check_governance(res)
    fail = _find_result(res, "PENDING cycles")
    assert fail["status"] == "FAIL" and "mine-unscored" in fail["detail"]
    assert "e14-recipes" not in fail["detail"]


@pytest.mark.parametrize("zone", ["UTC", "Asia/Seoul", "America/Los_Angeles"])
def test_the_24h_limit_is_the_same_in_every_timezone(repo_scoped_home, monkeypatch, zone):
    """Cycle timestamps are UTC: compared with local time, Seoul closed a cycle after 15 hours."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    repo_scoped_home("open-20h", "this-repo", (now - timedelta(hours=20)).isoformat())
    repo_scoped_home("abandoned-28h", "this-repo", (now - timedelta(hours=28)).isoformat())
    with monkeypatch.context() as m:
        m.setenv("TZ", zone)
        time.tzset()
        checks.check_governance(Results())
    time.tzset()
    conn = sqlite3.connect(str(Path(_TMP) / "data" / "loop-governance.db"))
    decisions = dict(conn.execute("SELECT task_id, decision FROM loop_cycles"))
    conn.close()
    assert decisions == {"open-20h": "PENDING", "abandoned-28h": "MOVE_ON"}
