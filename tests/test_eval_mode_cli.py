"""eval_mode.py init/summarize (docs/design/eval-mode.md). Every guard has a known-bad case.

The module is standalone stdlib; it is loaded by path (it must not need the fleet on sys.path).
Refusals that depend on the passwd home run in-process with `_passwd_home` pointed at a fake home,
so nothing is ever created under the real ~/.steadfaste-fleet.
"""
import hashlib
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "ops/scripts/fleet_lib/eval_mode.py"
spec = importlib.util.spec_from_file_location("eval_mode_under_test", SCRIPT)
em = importlib.util.module_from_spec(spec)
spec.loader.exec_module(em)


def _git_repo(path):
    path.mkdir(parents=True)
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    (path / "a.txt").write_text("x\n")
    subprocess.run(["git", "-C", str(path), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(path), "commit", "-qm", "init", "--no-verify"], check=True, env=env)
    return path


@pytest.fixture
def world(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".steadfaste-fleet").mkdir(parents=True)
    monkeypatch.setattr(em, "_passwd_home", lambda: Path(os.path.realpath(home)))
    ws = _git_repo(tmp_path / "ws")
    root = tmp_path / "root"
    root.mkdir()
    return {"home": home, "ws": ws, "root": root, "tmp": tmp_path, "env": {"FLEET_EVAL_ROOT": str(root)}}


def run_init(w, root=None, ws=None, deploy=None, env=None):
    return em.init(str(root or w["root"]), str(ws or w["ws"]), deploy, w["env"] if env is None else env)


def test_init_creates_layout_and_reports_commit(world):
    meta = run_init(world)
    assert len(meta["fleet_commit"]) == 40 and int(meta["fleet_commit"], 16) >= 0
    for d in ("data", "state", "logs", "tmp", "templates"):
        assert (world["root"] / d).is_dir()
    tpl = world["root"] / "templates" / "adversarial-reviewer-prompt.md"
    assert tpl.is_file() and hashlib.sha256(tpl.read_bytes()).hexdigest() == meta["template_sha256"]
    assert json.loads((world["root"] / "eval-root.json").read_text())["governed_repo"] == meta["governed_repo"]


def test_init_refuses_non_empty_root(world):
    (world["root"] / "leftover").write_text("x")
    with pytest.raises(em.Refusal, match="not empty"):
        run_init(world)
    assert [p.name for p in world["root"].iterdir()] == ["leftover"]       # nothing was created


def test_init_refuses_root_that_is_not_fleet_eval_root(world):
    other = world["tmp"] / "other"
    other.mkdir()
    with pytest.raises(em.Refusal, match="not FLEET_EVAL_ROOT"):
        run_init(world, env={"FLEET_EVAL_ROOT": str(other)})
    with pytest.raises(em.Refusal, match="FLEET_EVAL_ROOT is not set"):
        run_init(world, env={})


def test_init_refuses_root_under_the_deploy_dir(world):
    root = world["home"] / ".steadfaste-fleet" / "evalroot"
    root.mkdir()
    with pytest.raises(em.Refusal, match="refused home"):
        run_init(world, root=root, env={"FLEET_EVAL_ROOT": str(root)})
    assert list(root.iterdir()) == []


def test_init_refuses_root_under_deploy_home_argument(world):
    deploy = world["tmp"] / "deploy"
    root = deploy / "r"
    root.mkdir(parents=True)
    with pytest.raises(em.Refusal, match="refused home"):
        run_init(world, root=root, deploy=str(deploy), env={"FLEET_EVAL_ROOT": str(root)})
    # control: the same root is fine when it is not under the deploy home
    run_init(world, deploy=str(world["tmp"] / "elsewhere"))


def test_init_refuses_non_repo_and_unusual_repos(world):
    plain = world["tmp"] / "plain"
    plain.mkdir()
    with pytest.raises(em.Refusal, match="standalone git work tree"):
        run_init(world, ws=plain)
    with pytest.raises(em.Refusal, match="not a directory"):
        run_init(world, ws=world["tmp"] / "missing")
    sub = world["ws"] / "sub"
    sub.mkdir()
    (sub / ".git").mkdir()                   # a .git dir that is not a repo: not the top of a work tree
    with pytest.raises(em.Refusal):
        run_init(world, ws=sub)
    wt = world["tmp"] / "linked"
    subprocess.run(["git", "-C", str(world["ws"]), "worktree", "add", "-q", "-b", "wt", str(wt)], check=True)
    with pytest.raises(em.Refusal, match="standalone git work tree"):
        run_init(world, ws=wt)


def test_init_refuses_governed_repo_under_a_refused_home(world):
    repo = _git_repo(world["home"] / ".steadfaste-fleet" / "ws")
    with pytest.raises(em.Refusal, match="governed repo is under a refused home"):
        run_init(world, ws=repo)


def test_cli_contract_runs_isolated_and_prints_one_json_object(world):
    env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "HOME": str(world["home"]),
           "FLEET_EVAL_ROOT": str(world["root"])}
    cmd = [sys.executable, "-I", str(SCRIPT), "init", str(world["root"]), "--governed-repo", str(world["ws"])]
    p = subprocess.run(cmd, env=env, capture_output=True, text=True, cwd=world["tmp"])
    assert p.returncode == 0, p.stderr
    assert len(json.loads(p.stdout)["fleet_commit"]) == 40
    again = subprocess.run(cmd, env=env, capture_output=True, text=True)
    assert again.returncode == 2 and "root is not empty" in again.stderr and again.stdout == ""


# ── summarize ───────────────────────────────────────────────────────────────

def _build(world):
    run_init(world)
    root = world["root"]
    conn = sqlite3.connect(root / "data" / "loop-governance.db")
    conn.executescript("""
      CREATE TABLE loop_cycles (id INTEGER PRIMARY KEY, task_id TEXT, completeness REAL, quality REAL,
        progress REAL, composite REAL, decision TEXT, user_overrode INTEGER);
      CREATE TABLE adversarial_reviews (review_id TEXT PRIMARY KEY, cycle_id INTEGER UNIQUE, verdict TEXT);
      CREATE TABLE review_calls (review_id TEXT PRIMARY KEY, prompt_tokens INTEGER,
        completion_tokens INTEGER, estimated_cost_usd REAL);
      INSERT INTO loop_cycles VALUES (1,'a',8,8,8,8,'MOVE_ON',0),(2,'b',6,6,6,6,'MOVE_ON',0),
        (3,'c',9,9,9,9,'MOVE_ON',1),(4,'d',0,0,0,0,'PENDING',NULL),(5,'e',5,5,5,5,'MOVE_ON',0);
      INSERT INTO adversarial_reviews VALUES ('r1',1,'CLEAN'),('r2',2,'SKIPPED'),('r3',5,'FINDINGS');
      INSERT INTO review_calls VALUES ('c1',100,20,0.01),('c2',50,10,NULL);
    """)
    conn.commit()
    conn.close()
    lines = [
        {"role": "loop-governance", "tool": "begin_change", "refused": False, "dur_s": 0.1},
        {"role": "loop-governance", "tool": "begin_change", "refused": True, "dur_s": 0.1},
        {"role": "loop-governance", "tool": "end_change", "refused": True, "dur_s": 9.0},
        {"role": "loop-governance", "tool": "end_change", "refused": False, "dur_s": 1.0},
        {"event": "close", "cycle_id": 1}, {"event": "close", "cycle_id": 2}, {"event": "close", "cycle_id": 3},
        {"event": "close_refusal", "reason": "FINDINGS"}, {"event": "close_refusal", "reason": "FINDINGS"},
        {"event": "close_refusal", "reason": "REVIEW_INCOMPLETE"},
        {"event": "review_skip", "class": "simple"},
        {"event": "review_call", "dur_s": 4.5}, {"event": "review_call", "dur_s": 1.5},
    ]
    (root / "logs" / "calls.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + '\n{"torn": ')
    return root


def test_summarize_exact_counts_on_a_hand_built_db(world):
    s = em.summarize(str(_build(world)))
    assert s["eval_root"]["fleet_commit"]
    assert s["cycles"] == {"count": 5, "closed": 3, "pending": 1, "refused_unclosed": 1, "unscored_closed": 0,
                           "mean": {"completeness": 7.6667, "quality": 7.6667, "progress": 7.6667,
                                    "composite": 7.6667}}
    assert s["calls"] == {"by_tool": {"begin_change": 2, "end_change": 2},
                          "refused_by_tool": {"begin_change": 1, "end_change": 1}}
    assert s["close_refusals"] == {"FINDINGS": 2, "REVIEW_INCOMPLETE": 1}
    assert s["reviews"] == {"count": 2, "verdicts": {"CLEAN": 1, "FINDINGS": 1}, "skipped": 1,
                            "cycle_level": 2, "blob_level": 0}
    assert s["closed_without_verdict"] == 2            # cycles 2 (SKIPPED) and 3 (no row)
    assert s["review_simple_skips"] == 1 and s["overrides"] == 1
    assert s["review_calls"] == {"count": 2, "tokens": 180, "wall_s": 6.0, "estimated_cost_usd": 0.01,
                                 "unpriced": 1}
    assert s["bad_log_lines"] == 1


def test_summarize_is_read_only(world):
    root = _build(world)
    files = [root / "data" / "loop-governance.db", root / "logs" / "calls.jsonl", root / "eval-root.json"]
    before = [(f.read_bytes(), f.stat().st_mtime_ns) for f in files]
    listing = sorted(str(p) for p in root.rglob("*"))
    em.summarize(str(root))
    assert [(f.read_bytes(), f.stat().st_mtime_ns) for f in files] == before
    assert sorted(str(p) for p in root.rglob("*")) == listing          # no -wal/-shm/journal left behind


def test_summarize_reads_one_snapshot_while_a_server_writes(world, monkeypatch):
    """Known-bad control: without the single read transaction the review inserted between the first and
    second SELECT is counted, and closed_without_verdict disagrees with reviews in the same report."""
    root = _build(world)
    db = root / "data" / "loop-governance.db"
    w = sqlite3.connect(db)
    w.execute("PRAGMA journal_mode=WAL")
    w.commit()
    w.close()
    real_query, calls = em._query, []

    def interleaved(conn, sql, params=()):
        rows = real_query(conn, sql, params)
        if not calls:                                   # right after the cycles read, a "server" writes
            calls.append(1)
            x = sqlite3.connect(db)
            x.execute("INSERT INTO loop_cycles VALUES (9,'z',7,7,7,7,'MOVE_ON',0)")
            x.execute("INSERT INTO adversarial_reviews VALUES ('r9',9,'CLEAN')")
            x.commit()
            x.close()
        return rows

    monkeypatch.setattr(em, "_query", interleaved)
    s = em.summarize(str(root))
    assert calls and s["cycles"]["count"] == 5
    assert s["reviews"]["count"] == 2 and s["reviews"]["verdicts"] == {"CLEAN": 1, "FINDINGS": 1}
    monkeypatch.setattr(em, "_query", real_query)
    assert em.summarize(str(root))["cycles"]["count"] == 6      # the write really landed afterwards


def test_summarize_fresh_root_has_no_cycles_and_a_missing_root_is_refused(world):
    run_init(world)
    s = em.summarize(str(world["root"]))
    assert s["cycles"] == {} and s["reviews"]["count"] == 0 and s["calls"]["by_tool"] == {}
    with pytest.raises(em.Refusal):
        em.summarize(str(world["tmp"] / "nowhere"))


def test_summarize_cli_exit_codes(world):
    root = _build(world)
    ok = subprocess.run([sys.executable, "-I", str(SCRIPT), "summarize", str(root)], capture_output=True, text=True)
    assert ok.returncode == 0 and json.loads(ok.stdout)["cycles"]["count"] == 5
    bad = subprocess.run([sys.executable, "-I", str(SCRIPT), "summarize", str(world["tmp"])],
                         capture_output=True, text=True)
    assert bad.returncode == 2 and bad.stdout == ""
