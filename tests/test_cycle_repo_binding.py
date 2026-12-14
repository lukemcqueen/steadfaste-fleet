"""A governance cycle belongs to the repo whose session opened it.

Measured 2026-12-14: a session in one repo quoted a cycle id opened by ANOTHER repo's session
when running the adversarial review, and read that repo's blocking finding as its own. A cycle
id is a bare integer in a database every repo shares, so the binding has to be enforced where
the id is accepted: feedback_accept, feedback_override and the reviewer's --cycle-id.

Hermetic: temp store and state dir, never the live database.
"""
import importlib.util
import os
import sqlite3
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SERVER = REPO / "mcp-servers" / "loop-gov-mcp.py"
REVIEWER = REPO / "ops" / "scripts" / "orch-bus" / "adversarial-review.py"


def _load(path, name):
    spec = importlib.util.spec_from_file_location(f"{name}_{os.urandom(3).hex()}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def mod(tmp_path):
    m = _load(SERVER, "lgm_repo_binding")
    m.LOOP_DB = tmp_path / "loop.db"
    m._SCHEMA_DONE.clear()
    m.GOVERNANCE_STATE_DIR = tmp_path / "state"
    m.GOVERNANCE_STATE_DIR.mkdir()
    return m


def _as(mod, monkeypatch, slug, session="sess-a"):
    """Make the caller look like a session in repo `slug`."""
    monkeypatch.setattr(mod, "_read_lock", lambda args=None: {"repo_slug": slug})
    monkeypatch.setattr(mod, "get_session_id", lambda args=None: session)


def _text(res):
    return res.content[0].text


def test_a_new_cycle_records_the_repo_that_opened_it(mod):
    cid = mod._create_pending_cycle("t1", "sess-a", "x", repo_slug="repo-a")
    row = sqlite3.connect(str(mod.LOOP_DB)).execute(
        "SELECT repo_slug FROM loop_cycles WHERE id=?", (cid,)).fetchone()
    assert row[0] == "repo-a"


@pytest.mark.parametrize("tool", ["_feedback_accept", "_feedback_override"])
def test_another_repos_cycle_cannot_be_scored_or_overridden(mod, monkeypatch, tool):
    foreign = mod._create_pending_cycle("t-foreign", "sess-other", "x", repo_slug="repo-a")
    _as(mod, monkeypatch, "repo-b")
    out = _text(getattr(mod, tool)({"cycle_id": foreign, "note": "n"}))
    assert "belongs to repo 'repo-a'" in out, out
    state = sqlite3.connect(str(mod.LOOP_DB)).execute(
        "SELECT decision FROM loop_cycles WHERE id=?", (foreign,)).fetchone()[0]
    assert state == "PENDING"                       # refused, nothing written


@pytest.mark.parametrize("tool", ["_feedback_accept", "_feedback_override"])
def test_the_owning_repo_can_still_use_its_cycle(mod, monkeypatch, tool):
    """Control: the same call from the repo that opened the cycle works."""
    own = mod._create_pending_cycle("t-own", "sess-a", "x", repo_slug="repo-a")
    _as(mod, monkeypatch, "repo-a")
    out = _text(getattr(mod, tool)({"cycle_id": own, "note": "n", "completeness": 8, "quality": 8, "progress": 8}))
    assert "belongs to repo" not in out, out
    state = sqlite3.connect(str(mod.LOOP_DB)).execute(
        "SELECT decision FROM loop_cycles WHERE id=?", (own,)).fetchone()[0]
    assert state != "PENDING"


def test_a_cycle_with_no_recorded_repo_is_refused_unless_it_is_mine(mod, monkeypatch):
    legacy = mod._create_pending_cycle("t-legacy", "sess-other", "x")      # no repo recorded
    mine = mod._create_pending_cycle("t-mine", "sess-a", "x")
    _as(mod, monkeypatch, "repo-a", session="sess-a")
    assert "no recorded repo" in _text(mod._feedback_accept({"cycle_id": legacy, "note": "n"}))
    assert "no recorded repo" not in _text(mod._feedback_accept({"cycle_id": mine, "note": "n"}))


def test_the_guard_can_fail(mod, monkeypatch):
    """Negative control: with the guard neutralised the foreign cycle IS scored."""
    foreign = mod._create_pending_cycle("t-foreign", "sess-other", "x", repo_slug="repo-a")
    _as(mod, monkeypatch, "repo-b")
    monkeypatch.setattr(mod, "_foreign_cycle_reason", lambda *a, **k: None)
    mod._feedback_accept({"cycle_id": foreign, "note": "n", "completeness": 8,
                          "quality": 8, "progress": 8})
    state = sqlite3.connect(str(mod.LOOP_DB)).execute(
        "SELECT decision FROM loop_cycles WHERE id=?", (foreign,)).fetchone()[0]
    assert state != "PENDING"


# ── the reviewer (adversarial-review.py --cycle-id) ───────────────────────────────

def _store(tmp_path, rows):
    db = tmp_path / "rev.db"
    conn = sqlite3.connect(str(db))
    conn.execute("CREATE TABLE loop_cycles (id INTEGER PRIMARY KEY, repo_slug TEXT)")
    conn.executemany("INSERT INTO loop_cycles (id, repo_slug) VALUES (?, ?)", rows)
    conn.commit()
    conn.close()
    return db


def test_the_reviewer_refuses_another_repos_cycle(tmp_path):
    rev = _load(REVIEWER, "adv_rev_binding")
    db = _store(tmp_path, [(1, "repo-a"), (2, None)])
    assert "belongs to repo 'repo-a'" in rev._foreign_cycle_reason(db, 1, caller_slug="repo-b")
    assert "no recorded repo" in rev._foreign_cycle_reason(db, 2, caller_slug="repo-b")
    assert rev._foreign_cycle_reason(db, 1, caller_slug="repo-a") is None       # control
    assert rev._foreign_cycle_reason(db, 99, caller_slug="repo-b") is None      # unknown id: review reports it


def test_the_reviewer_cli_exits_before_reviewing_a_foreign_cycle(tmp_path, monkeypatch, capsys):
    rev = _load(REVIEWER, "adv_rev_cli")
    db = _store(tmp_path, [(1, "repo-a")])
    material = tmp_path / "m.md"
    material.write_text("plan")
    monkeypatch.setattr(rev, "_caller_repo_slug", lambda start=None: "repo-b")
    monkeypatch.setattr("sys.argv", ["adversarial-review.py", "--cycle-id", "1", "--reviewer-id",
                                     "x", "--material-file", str(material), "--review",
                                     "--db", str(db)])
    rc = rev.main()
    assert rc == 2
    assert "belongs to repo 'repo-a'" in capsys.readouterr().err


def test_a_missing_store_is_not_created_by_the_guard(tmp_path):
    """ADV-14299-2: a mistyped --db must not leave a stray empty database behind."""
    rev = _load(REVIEWER, "adv_rev_nodb")
    missing = tmp_path / "typo.db"
    assert rev._foreign_cycle_reason(missing, 1, caller_slug="repo-b") is None
    assert not missing.exists()


def test_repo_flag_names_the_repo_the_review_is_for(tmp_path, monkeypatch, capsys):
    """ADV-14299-1: an orchestrator running from some other directory names the repo."""
    import subprocess
    rev = _load(REVIEWER, "adv_rev_repoflag")
    repo = tmp_path / "repo-b"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    assert rev._caller_repo_slug(repo) == "repo-b"
    db = _store(tmp_path, [(1, "repo-a")])
    material = tmp_path / "m.md"
    material.write_text("plan")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["adversarial-review.py", "--cycle-id", "1", "--reviewer-id",
                                     "x", "--material-file", str(material), "--review",
                                     "--db", str(db), "--repo", str(repo)])
    assert rev.main() == 2
    assert "not 'repo-b'" in capsys.readouterr().err
