"""
MCP Close-Out Test Suite — score before moving to a new task (2026-08-08).

Luke directive: agents must close out/score before moving to a new task.
Regression coverage for the two enforcement upgrades in
mcp-servers/loop-gov-mcp.py:

  1. end_change() BLOCKS releasing the lock while the task's cycle is
     unscored (was: warning-only, lock released anyway → PENDING leak).
  2. begin_change() REFUSES a new task while this session still holds
     unscored PENDING cycles from earlier tasks (was: only the lock was
     checked → a session could stack unbounded PENDING cycles).

The proof-of-bug sequence that motivated this: begin(A) → end(A) unscored
(lock released, cycle PENDING) → begin(B) succeeded → two PENDING cycles
for one session, only caught later by the doctor at push time.
"""

import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

_MCP_PATH = Path(__file__).resolve().parents[2] / "mcp-servers" / "loop-gov-mcp.py"
_spec = importlib.util.spec_from_file_location("loop_gov_mcp", _MCP_PATH)
mcp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mcp)


@pytest.fixture
def isolated(monkeypatch):
    """Repoint the MCP module's DB + state dir to a temp sandbox."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        originals = {
            "LOOP_DB": mcp.LOOP_DB,
            "CONFIG_PATH": mcp.CONFIG_PATH,
            "CACHE_DB": mcp.CACHE_DB,
            "GOVERNANCE_STATE_DIR": mcp.GOVERNANCE_STATE_DIR,
            "FORCE_AUDIT_PATH": mcp.FORCE_AUDIT_PATH,
            "HOME": mcp.HOME,
        }
        mcp.LOOP_DB = tmp / "loop.db"
        mcp.CONFIG_PATH = tmp / "config.json"
        mcp.CACHE_DB = tmp / "cache.db"
        mcp.GOVERNANCE_STATE_DIR = tmp / "state"
        mcp.FORCE_AUDIT_PATH = mcp.GOVERNANCE_STATE_DIR / "force-acquire-audit.json"
        # Isolate from the real deployed-vs-repo dogfood check.
        # Arg-tolerant: _begin_change now calls _require_dogfood(session_repo).
        mcp._require_dogfood = lambda *a, **k: None
        # Isolate the complexity/adversarial review from the REAL repo:
        # give the sandbox its own tiny governed repo so the reviewer never
        # diffs this working tree (its 20-file mid-session diff made the
        # review fail on unrelated evidence-mismatch findings).
        import subprocess as sp
        repo = tmp / "steadfaste-fleet"
        repo.mkdir()
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        for argv in (["git", "init", "-q"], ["git", "add", "-A"]):
            sp.run(argv, cwd=repo, env=env, check=True, capture_output=True)
        (repo / "readme.txt").write_text("tiny sandbox change\n")
        worker = Path("ops/scripts/fleet-land.py")
        (repo / worker).parent.mkdir(parents=True)
        shutil.copyfile(_MCP_PATH.parents[1] / worker, repo / worker)
        sp.run(["git", "add", "-A"], cwd=repo, env=env, check=True, capture_output=True)
        sp.run(["git", "commit", "-qm", "tiny"], cwd=repo, env=env, check=True, capture_output=True)
        mcp.HOME = tmp
        monkeypatch.setenv("FLEET_SESSION_REPO", str(repo))
        monkeypatch.chdir(repo)
        yield tmp
        for k, v in originals.items():
            setattr(mcp, k, v)


def _pending_cycles(session_id: str):
    conn = mcp._db()
    rows = conn.execute(
        "SELECT id, task_id FROM loop_cycles "
        "WHERE session_id = ? AND decision = 'PENDING' AND user_overrode IS NULL",
        (session_id,),
    ).fetchall()
    conn.close()
    return rows


class TestEndChangeRequiresScoredCycle:
    def test_unscored_end_change_blocks_and_keeps_lock(self, isolated):
        args = {"session_id": "sess_1"}
        mcp._begin_change({"task_id": "task-A", "description": "test A", **args})
        result = mcp._end_change({"task_id": "task-A", **args})
        text = result.content[0].text
        assert "Cannot release lock" in text, text
        assert "NOT scored" in text, text
        # Lock must still be held
        assert (isolated / "state" / ".governance-sess_1.json").exists()

    def test_scored_end_change_releases(self, isolated):
        args = {"session_id": "sess_2"}
        mcp._begin_change({"task_id": "task-A", "description": "test A", **args})
        conn = mcp._db()
        row = conn.execute("SELECT id FROM loop_cycles WHERE task_id='task-A' ORDER BY id DESC LIMIT 1").fetchone()
        conn.close()
        mcp._feedback_accept({"cycle_id": row[0],
                              "note": "verified: pytest tests/test_x.py -q -> '1 passed in 0.02s'; "
                                      "diff: ops/scripts/foo.py (+3/-1) adds retry with timeout=5",
                              "completeness": 10, "quality": 9, "progress": 8, **args})
        result = mcp._end_change({"task_id": "task-A", **args})
        text = result.content[0].text
        assert "closed" in text, text
        assert not (isolated / "state" / ".governance-sess_2.json").exists()

    @pytest.mark.parametrize("startup_failed", [False, True])
    def test_delegated_release_tests_require_exact_queue_ack(self, isolated, monkeypatch, startup_failed):
        args = {"session_id": "sess_queue", "task_id": "task-queue"}
        mcp._begin_change({**args, "description": "test exact landing handoff"})
        tip = "b" * 40
        lock = isolated / "state" / ".governance-sess_queue.json"

        def focused_review(_lock, cycle):
            cycle["_focused_review_range"] = ("a" * 40, tip)
            cycle["_focused_review_ref"] = "refs/heads/main"

        def record(_lock, _cycle, _note, *, expect_tip, expect_ref, queue_only=False):
            assert expect_tip == tip and expect_ref == "refs/heads/main"
            assert lock.exists() == queue_only
            if queue_only:
                return next(acks)
            return f"queued {tip}; worker startup failed" if startup_failed else f"started {tip}"

        receipts = []

        def write_receipt(*args, **kwargs):
            receipts.append(kwargs["focused_range"][1])

        acks = iter(("", f"queued {tip}"))
        monkeypatch.setattr(mcp, "_focused_review_gate", focused_review)
        monkeypatch.setattr(mcp, "_adversarial_review_gate", lambda *_, **__: None)
        monkeypatch.setattr(mcp, "_review_bulk_gate", lambda *_, **__: None)
        monkeypatch.setattr(mcp, "_landing_owns_release_tests", lambda *_: True)
        monkeypatch.setattr(mcp, "_write_review_receipt", write_receipt)
        monkeypatch.setattr(mcp, "_record_landing", record)
        args.update(note="Focused tests passed", completeness=10, quality=9, progress=9)
        result = mcp._end_change(args)
        assert "did not queue reviewed tip" in result.content[0].text
        assert lock.exists() and receipts == []
        result = mcp._end_change(args)
        if startup_failed:
            assert "Promotion tests have not started. The landing sweep will retry." in result.content[0].text
        else:
            assert f"started {tip}" in result.content[0].text
        assert receipts == [tip]
        assert not lock.exists()

    @pytest.mark.parametrize("worker_damage", ["missing", "modified", "unknown-repo", "rev-parse", "hash-object"])
    def test_invalid_source_worker_cannot_acknowledge_delegated_tests(self, isolated, monkeypatch, worker_damage):
        repo = isolated / "steadfaste-fleet"
        args = {"session_id": "sess_worker", "task_id": "task-worker"}
        mcp._begin_change({**args, "description": "verify release worker integrity"})
        tip = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        ref = subprocess.check_output(["git", "symbolic-ref", "HEAD"], text=True).strip()
        worker = repo / "ops/scripts/fleet-land.py"
        if worker_damage == "missing":
            worker.unlink()
        elif worker_damage == "modified":
            worker.write_text(f"print('queued {tip}')\n")
        elif worker_damage == "unknown-repo":
            monkeypatch.setattr(mcp, "_git_common_dir", lambda *_: None)
        else:
            real_run = subprocess.run

            def partial_worker_identity(cmd, *args, **kwargs):
                completed = real_run(cmd, *args, **kwargs)
                if cmd[:1] == ["git"] and worker_damage in cmd and any("fleet-land.py" in str(arg) for arg in cmd):
                    assert completed.returncode == 0 and completed.stdout
                    return subprocess.CompletedProcess(cmd, 128, completed.stdout, "failed after partial output")
                return completed

            monkeypatch.setattr(mcp.subprocess, "run", partial_worker_identity)

        deployed = isolated / "deploy/scripts/fleet-land.py"
        deployed.parent.mkdir(parents=True)
        deployed.write_text(f"print('queued {tip}')\n")
        monkeypatch.setenv("FLEET_DEPLOY_HOME", str(deployed.parent.parent))
        monkeypatch.delenv("FLEET_NO_HARNESS_CLEANUP", raising=False)

        def focused_review(_lock, cycle):
            cycle.update(_focused_review_range=("a" * 40, tip), _focused_review_ref=ref)

        monkeypatch.setattr(mcp, "_focused_review_gate", focused_review)
        monkeypatch.setattr(mcp, "_adversarial_review_gate", lambda *_, **__: None)
        monkeypatch.setattr(mcp, "_review_bulk_gate", lambda *_, **__: None)
        monkeypatch.setattr(mcp, "_landing_owns_release_tests", lambda *_: True)
        monkeypatch.setattr(mcp, "_write_review_receipt", lambda *_, **__: pytest.fail("worker cannot authorize a receipt"))
        result = mcp._end_change({**args, "note": "Focused tests passed", "completeness": 9,
                                  "quality": 9, "progress": 9})
        reason = ("could not establish the repository identity" if worker_damage == "unknown-repo"
                  else "exact source release worker is missing or differs")
        assert reason in result.content[0].text
        assert (isolated / "state" / ".governance-sess_worker.json").exists()

    @pytest.mark.parametrize("note", ["Tests passed", "Tests passed\nHold landing: wait for the operator"])
    @pytest.mark.parametrize("advance_branch", [False, True])
    def test_ordinary_close_cannot_queue_a_commit_made_after_release(self, isolated, monkeypatch, note, advance_branch):
        args = {"session_id": "sess_ordinary", "task_id": "task-ordinary"}
        repo = isolated / "steadfaste-fleet"

        def git(*argv):
            return subprocess.check_output(["git", "-C", str(repo), *argv], text=True).strip()

        git("config", "fleet.autoland", "true")
        base = git("rev-parse", "HEAD")
        git("config", "remote.origin.url", ".")
        git("update-ref", "refs/remotes/origin/main", base)
        git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "reviewed")
        tip = git("rev-parse", "HEAD")
        mcp._begin_change({**args, "description": "test exact ordinary handoff"})
        release = mcp._release_lock
        reviewed_ref = git("symbolic-ref", "HEAD")

        def advance_after_release(close_args):
            release(close_args)
            if advance_branch:
                git("switch", "-qc", "next-session")
            else:
                git("-c", "user.name=t", "-c", "user.email=t@example.com",
                    "commit", "-q", "--allow-empty", "-m", "next session's change")

        def focused_review(_lock, cycle):
            cycle["_focused_review_range"] = (base, tip)
            cycle["_focused_review_ref"] = reviewed_ref

        monkeypatch.delenv("FLEET_NO_HARNESS_CLEANUP", raising=False)
        monkeypatch.setenv("STEADFASTE_STATE_DIR", str(isolated / "state"))
        monkeypatch.setattr(mcp, "_run_cleanup", lambda _: "")
        monkeypatch.setattr(mcp, "_focused_review_gate", focused_review)
        monkeypatch.setattr(mcp, "_adversarial_review_gate", lambda *_, **__: None)
        monkeypatch.setattr(mcp, "_review_bulk_gate", lambda *_, **__: None)
        monkeypatch.setattr(mcp, "_landing_owns_release_tests", lambda *_: "Hold landing:" not in note)
        monkeypatch.setattr(mcp, "_test_receipt_gate", lambda *_: (False, "tests passed"))
        monkeypatch.setattr(mcp, "_write_review_receipt", lambda *_, **__: None)
        monkeypatch.setattr(mcp, "_release_lock", advance_after_release)
        result = mcp._end_change({**args, "note": note, "completeness": 10, "quality": 9, "progress": 9})
        mismatch = "reviewed source branch" if advance_branch else "reviewed tip"
        expected = "held back" if "Hold landing:" in note else f"{mismatch} no longer matches"
        assert expected in result.content[0].text
        assert (git("rev-parse", "HEAD") == tip) == advance_branch
        queue = (isolated / "state" / "land-ready").glob("*/branch-*.json")
        assert [json.loads(record.read_text())["tip"] for record in queue] == ([] if "Hold landing:" in note else [tip])

    @pytest.mark.parametrize("query", ["config", "symbolic-ref"])
    def test_failed_release_eligibility_never_invokes_worker(self, isolated, monkeypatch, query):
        repo = isolated / "steadfaste-fleet"
        args = {"session_id": "sess_eligibility", "task_id": "task-eligibility"}

        def git(*argv):
            return subprocess.check_output(["git", "-C", str(repo), *argv], text=True).strip()

        base = git("rev-parse", "HEAD")
        git("config", "fleet.autoland", "true")
        git("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "reviewed")
        tip, ref = git("rev-parse", "HEAD"), git("symbolic-ref", "HEAD")
        mcp._begin_change({**args, "description": "verify ordinary close under Git failure"})
        real_run = subprocess.run
        failures = []
        tests_checked = []

        def partial_status(cmd, *args, **kwargs):
            result = real_run(cmd, *args, **kwargs)
            if cmd[:1] == ["git"] and query in cmd and result.returncode == 0 and result.stdout:
                failures.append(cmd)
                return subprocess.CompletedProcess(cmd, 128, result.stdout, "failed after partial stdout")
            return result

        def focused_review(_lock, cycle):
            cycle.update(_focused_review_range=(base, tip), _focused_review_ref=ref)

        def normal_tests_gate(*_):
            tests_checked.append(tip)
            return False, "ordinary receipt passed"

        monkeypatch.setattr(mcp.subprocess, "run", partial_status)
        monkeypatch.delenv("FLEET_NO_HARNESS_CLEANUP", raising=False)
        monkeypatch.setattr(mcp, "_run_cleanup", lambda _: "")
        monkeypatch.setattr(mcp, "_focused_review_gate", focused_review)
        monkeypatch.setattr(mcp, "_adversarial_review_gate", lambda *_, **__: None)
        monkeypatch.setattr(mcp, "_review_bulk_gate", lambda *_, **__: None)
        monkeypatch.setattr(mcp, "_test_receipt_gate", normal_tests_gate)
        monkeypatch.setattr(mcp, "_write_review_receipt", lambda *_, **__: None)
        monkeypatch.setattr(mcp, "_record_landing", lambda *_, **__: pytest.fail("unverified worker invocation"))
        result = mcp._end_change({**args, "note": "ordinary tests passed", "completeness": 10,
                                  "quality": 9, "progress": 9})
        assert "ordinary receipt passed" in result.content[0].text
        assert failures and tests_checked == [tip]
        assert not (isolated / "state" / ".governance-sess_eligibility.json").exists()

    def test_empty_range_close_still_applies_an_exact_hold(self, isolated, monkeypatch):
        args = {"session_id": "sess_hold", "task_id": "task-hold"}
        repo = isolated / "steadfaste-fleet"
        worker = _MCP_PATH.parents[1] / "ops/scripts/fleet-land.py"
        subprocess.run(["git", "-C", str(repo), "config", "fleet.autoland", "true"], check=True)
        tip = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        monkeypatch.delenv("FLEET_NO_HARNESS_CLEANUP", raising=False)
        monkeypatch.setenv("STEADFASTE_STATE_DIR", str(isolated / "state"))
        monkeypatch.setattr(mcp, "_run_cleanup", lambda _: "")
        subprocess.run([mcp.sys.executable, str(worker), "record", "--repo", str(repo),
                        "--expect-tip", tip, "--queue-only"], check=True, capture_output=True)
        queue = list((isolated / "state" / "land-ready").glob("*/branch-*.json"))
        assert len(queue) == 1
        subprocess.run(["git", "-C", str(repo), "config", "remote.origin.url", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "update-ref", "refs/remotes/origin/main", tip], check=True)
        mcp._begin_change({**args, "description": "hold an empty promotion range"})
        release = mcp._release_lock

        def release_after_hold(close_args):
            assert not queue[0].exists(), "a sweep at release must not see the old record"
            release(close_args)

        monkeypatch.setattr(mcp, "_release_lock", release_after_hold)
        result = mcp._end_change({**args, "note": "Hold landing: wait for the operator",
                                  "completeness": 10, "quality": 9, "progress": 9})
        assert "held back" in result.content[0].text
        assert not queue[0].exists()

    def test_detached_hold_cannot_publish_a_receipt(self, isolated, monkeypatch):
        args = {"session_id": "sess_detached_hold", "task_id": "task-detached-hold"}
        repo = isolated / "steadfaste-fleet"
        subprocess.run(["git", "-C", str(repo), "switch", "-q", "--detach"], check=True)
        tip = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        subprocess.run(["git", "-C", str(repo), "config", "remote.origin.url", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "update-ref", "refs/remotes/origin/main", tip], check=True)
        mcp._begin_change({**args, "description": "attempt a detached hold"})
        monkeypatch.delenv("FLEET_NO_HARNESS_CLEANUP", raising=False)
        monkeypatch.setattr(mcp, "_write_review_receipt", lambda *_, **__: pytest.fail("detached hold authorized push"))
        result = mcp._end_change({**args, "note": "Hold landing: wait for the operator",
                                  "completeness": 10, "quality": 9, "progress": 9})
        assert "requires a named source branch" in result.content[0].text
        assert (isolated / "state" / ".governance-sess_detached_hold.json").exists()

    @pytest.mark.parametrize("mode", ["cleanup-disabled", "evaluation"])
    def test_isolated_close_with_hold_does_not_require_landing_or_authorize_push(self, isolated, monkeypatch, mode):
        args = {"session_id": "sess_isolated_hold", "task_id": "task-isolated-hold"}
        mcp._begin_change({**args, "description": "record an isolated close"})
        if mode == "evaluation":
            monkeypatch.setattr(mcp, "_EVAL", SimpleNamespace(backend="llm"))
        else:
            monkeypatch.setenv("FLEET_NO_HARNESS_CLEANUP", "1")

        def focused_review(_lock, cycle):
            cycle["_focused_review_range"] = ("a" * 40, "b" * 40)
            cycle["_focused_review_ref"] = "refs/heads/main"

        def forbidden(*args, **kwargs):
            pytest.fail("isolated hold attempted a publication action")

        monkeypatch.setattr(mcp, "_focused_review_gate", focused_review)
        monkeypatch.setattr(mcp, "_test_receipt_gate", lambda *_: (False, "tests passed"))
        monkeypatch.setattr(mcp, "_adversarial_review_gate", lambda *_, **__: None)
        monkeypatch.setattr(mcp, "_review_bulk_gate", lambda *_, **__: None)
        monkeypatch.setattr(mcp, "_record_landing", forbidden)
        monkeypatch.setattr(mcp, "_write_review_receipt", forbidden)
        result = mcp._end_change({**args, "note": "Hold landing: evaluation fixture",
                                  "completeness": 10, "quality": 9, "progress": 9})
        assert "no push authorized" in result.content[0].text
        assert not (isolated / "state" / ".governance-sess_isolated_hold.json").exists()

    def test_override_with_reason_releases(self, isolated):
        """An override also has to leave a closed-out record (2026-09-23):
        a decision correction is not a measurement, so it carries the reason."""
        args = {"session_id": "sess_3"}
        mcp._begin_change({"task_id": "task-A", "description": "test A", **args})
        conn = mcp._db()
        row = conn.execute("SELECT id FROM loop_cycles WHERE task_id='task-A' ORDER BY id DESC LIMIT 1").fetchone()
        conn.close()
        mcp._feedback_override({"cycle_id": row[0], "correct_decision": "STOP",
                                "note": "spike: ran python3 spike.py --dry-run -> 'dry-run ok, 0 writes'; "
                                        "diff: none committed (throwaway prototype, discarded)",
                                "unscored_reason": "spike discarded — nothing to measure",
                                **args})
        result = mcp._end_change({"task_id": "task-A", **args})
        assert "closed" in result.content[0].text


class TestBeginChangeCloseOutGate:
    def test_begin_new_task_refused_while_prior_pending(self, isolated):
        """The leak sequence: end(A) unscored is now impossible (blocked),
        but test the defensive gate directly: simulate a prior PENDING cycle
        (e.g. pre-fix leftover) and verify begin_change refuses."""
        args = {"session_id": "sess_4"}
        mcp._begin_change({"task_id": "task-A", "description": "test A", **args})
        # Force-release A's lock WITHOUT scoring (simulating a pre-fix leak)
        mcp._release_lock(args)
        result = mcp._begin_change({"task_id": "task-B", "description": "test B", **args})
        text = result.content[0].text
        assert "Close out your previous task" in text, text
        assert "task-A" in text
        # No new lock, no new cycle
        assert not (isolated / "state" / ".governance-sess_4.json").exists()
        pending = _pending_cycles("sess_4")
        assert len(pending) == 1 and pending[0]["task_id"] == "task-A"

    def test_begin_allowed_after_scoring_prior(self, isolated):
        args = {"session_id": "sess_5"}
        mcp._begin_change({"task_id": "task-A", "description": "test A", **args})
        mcp._release_lock(args)
        # Score A, then B is allowed
        conn = mcp._db()
        row = conn.execute("SELECT id FROM loop_cycles WHERE task_id='task-A' ORDER BY id DESC LIMIT 1").fetchone()
        conn.close()
        mcp._feedback_accept({"cycle_id": row[0], "note": "done",
                              "completeness": 10, "quality": 8, "progress": 9, **args})
        result = mcp._begin_change({"task_id": "task-B", "description": "test B", **args})
        assert "Governance session started" in result.content[0].text
        # cleanup
        conn = mcp._db()
        row = conn.execute("SELECT id FROM loop_cycles WHERE task_id='task-B' ORDER BY id DESC LIMIT 1").fetchone()
        conn.close()
        mcp._feedback_accept({"cycle_id": row[0], "note": "done",
                              "completeness": 10, "quality": 8, "progress": 9, **args})
        mcp._end_change({"task_id": "task-B", **args})

    def test_hook_cycles_do_not_trip_gate(self, isolated):
        """Pre-commit hook cycles carry session_id NULL — they must never
        block an interactive session's begin_change."""
        args = {"session_id": "sess_6"}
        conn = mcp._db()
        conn.execute(
            "INSERT INTO loop_cycles (task_id, cycle_num, completeness, quality, progress, composite, no_progress, decision, user_overrode, session_id) "
            "VALUES ('precommit-repo-main/some-subject', 1, 0, 0, 0, 0, 0, 'LOOP', NULL, NULL)"
        )
        conn.commit()
        conn.close()
        result = mcp._begin_change({"task_id": "task-A", "description": "test A", **args})
        assert "Governance session started" in result.content[0].text
        # cleanup
        conn = mcp._db()
        row = conn.execute("SELECT id FROM loop_cycles WHERE task_id='task-A' ORDER BY id DESC LIMIT 1").fetchone()
        conn.close()
        mcp._feedback_accept({"cycle_id": row[0], "note": "done",
                              "completeness": 10, "quality": 8, "progress": 9, **args})
        mcp._end_change({"task_id": "task-A", **args})
