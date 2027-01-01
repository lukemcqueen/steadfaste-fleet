"""Cleanup is mechanical: end_change and begin_change run the janitors (2026-12-17).

Agents were not cleaning up after themselves (worktrees, temp trees). The harness now
runs agent-janitor.py and disk-cleanup.py after every close and before every start,
and names what is still left. Hermetic: stub janitor scripts in a scratch deploy home.

Run: python3 -m pytest tests/test_harness_cleanup.py -q
"""
from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

pytest.importorskip("mcp")
REPO = Path(__file__).resolve().parents[1]
SERVER = REPO / "mcp-servers" / "loop-gov-mcp.py"


@pytest.fixture
def gov(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("loop_gov_cleanup_under_test", SERVER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.delenv("FLEET_NO_HARNESS_CLEANUP", raising=False)
    deploy = tmp_path / "deploy"
    (deploy / "scripts").mkdir(parents=True)
    monkeypatch.setenv("FLEET_DEPLOY_HOME", str(deploy))
    return mod


def _stub(gov, name, body):
    deploy = Path(__import__("os").environ["FLEET_DEPLOY_HOME"])
    (deploy / "scripts" / name).write_text(body)


def test_cleanup_runs_both_janitors_and_reports_their_actions(gov, tmp_path):
    log = tmp_path / "ran.txt"
    _stub(gov, "agent-janitor.py",
          f"import sys\nopen({str(log)!r},'a').write('J '+' '.join(sys.argv[1:])+'\\n')\n"
          "print('removed finished worktree: /x/wt1')\n")
    _stub(gov, "disk-cleanup.py",
          f"import sys\nopen({str(log)!r},'a').write('D '+' '.join(sys.argv[1:])+'\\n')\n")
    out = gov._run_cleanup(tmp_path)
    ran = log.read_text()
    assert "J --apply --no-tasks --quiet --repo " in ran and "D --apply" in ran
    assert "removed finished worktree: /x/wt1" in out and "Cleanup (automatic)" in out


def test_leftover_worktrees_are_named(gov, tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    for args in (["init", "-q"], ["-c", "user.email=a@b", "-c", "user.name=a", "commit",
                                  "-q", "--allow-empty", "-m", "x"],
                 ["worktree", "add", "-q", str(tmp_path / "wt"), "-b", "side"]):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    _stub(gov, "agent-janitor.py", "")
    _stub(gov, "disk-cleanup.py", "")
    out = gov._run_cleanup(repo)
    assert "Still present" in out and str(tmp_path / "wt") in out


def test_a_failing_janitor_is_reported_not_raised(gov, tmp_path):
    _stub(gov, "agent-janitor.py", "raise SystemExit(3)\n")
    _stub(gov, "disk-cleanup.py", "")
    assert "agent-janitor.py exited 3" in gov._run_cleanup(tmp_path)


def test_opt_out_env_is_the_only_off_switch_and_is_test_only(gov, monkeypatch, tmp_path):
    _stub(gov, "agent-janitor.py", "print('removed finished worktree: /x')\n")
    monkeypatch.setenv("FLEET_NO_HARNESS_CLEANUP", "1")
    assert gov._run_cleanup(tmp_path) == ""          # negative control: the switch works


def test_wiring_end_after_release_and_begin_before_the_lock():
    src = SERVER.read_text()
    end = src[src.index("def _end_change("):src.index("def _receipt_close_note(")]
    assert end.index("_release_lock(args)") < end.index("_run_cleanup(_lock_repo(lock))")
    assert "{receipt_note}{landing_note}{cleanup_note}" in end
    begin = src[src.index("def _begin_change("):src.index("def _begin_change_inner(")]
    assert begin.index("_run_cleanup(") < begin.index("_begin_change_inner(args)")
    assert '"begin_change": _begin_change,' in src


def test_conftest_keeps_every_other_test_off_the_host():
    assert "FLEET_NO_HARNESS_CLEANUP" in (REPO / "tests" / "conftest.py").read_text()


def test_cleanup_tolerates_undecodable_output(gov, tmp_path):
    """Non-UTF-8 bytes from a janitor must not raise (decoded with errors=replace)."""
    _stub(gov, "agent-janitor.py",
          "import sys\nsys.stdout.buffer.write(b'removed finished worktree: /x/\\xff\\xfe\\n')\n")
    _stub(gov, "disk-cleanup.py", "")
    assert "removed finished worktree: /x/" in gov._run_cleanup(tmp_path)


def test_end_change_survives_a_raising_cleanup_and_says_so():
    """The close path must report, not propagate, a cleanup failure (lock is already released)."""
    src = SERVER.read_text()
    end = src[src.index("def _end_change("):src.index("def _receipt_close_note(")]
    block = end[end.index("try:\n        cleanup_note"):end.index("{receipt_note}{landing_note}{cleanup_note}")]
    assert "except Exception" in block and "! cleanup failed: {e}" in block


# ── The landing step of a close (fleet-land.py) ──────────────────────────────
def _landing_stub(gov, tmp_path, body=""):
    log = tmp_path / "landing.txt"
    (tmp_path / ".git").mkdir()
    _stub(gov, "fleet-land.py", f"import sys\nopen({str(log)!r}, 'w').write('|'.join(sys.argv[1:]))\n" + body)
    return log


def test_a_close_hands_the_branch_to_the_landing_step(gov, tmp_path):
    log = _landing_stub(gov, tmp_path, "print('recorded; this session lands')\n")
    lock = {"repo_path": str(tmp_path), "task_id": "t1"}
    assert "Landing: recorded; this session lands" in gov._record_landing(lock, 7, "all done")
    assert log.read_text() == f"record|--repo|{tmp_path}|--cycle|7|--task|t1"
    gov._record_landing(lock, 7, "Fixed: x\nHold landing: waits for the schema change")
    assert log.read_text().endswith("|--hold=waits for the schema change")


@pytest.mark.parametrize("line, reason", [
    ("Hold landing:", "no reason given"), ("Hold landing:\nFixed: x", "no reason given"),
    ("**Hold landing:** the schema", "the schema"), ("- **Hold landing**: the schema", "the schema"),
    ("> hold landing : `the schema`", "the schema"), ("Hold landing: --not-a-flag", "--not-a-flag")])
def test_known_bad_a_hold_in_any_spelling_still_holds(gov, tmp_path, line, reason):
    log = _landing_stub(gov, tmp_path)
    gov._record_landing({"repo_path": str(tmp_path), "task_id": "t1"}, 7, f"Fixed: y\n{line}")
    assert log.read_text().endswith(f"|--hold={reason}")


def test_a_note_that_only_mentions_the_hold_does_not_hold(gov, tmp_path):
    log = _landing_stub(gov, tmp_path)
    gov._record_landing({"repo_path": str(tmp_path), "task_id": "t1"}, 7, "Hold landing is documented\nsee `Hold landing:`")
    assert "--hold" not in log.read_text()


def test_a_failing_landing_step_is_reported_not_raised(gov, tmp_path):
    _landing_stub(gov, tmp_path, "sys.exit('no such branch')\n")
    assert "no such branch" in gov._record_landing({"repo_path": str(tmp_path)}, 7, "")


def test_the_landing_step_is_off_in_tests(gov, monkeypatch, tmp_path):
    log = _landing_stub(gov, tmp_path)
    monkeypatch.setenv("FLEET_NO_HARNESS_CLEANUP", "1")
    assert gov._record_landing({"repo_path": str(tmp_path)}, 7, "") == "" and not log.exists()


def test_landing_is_queued_before_release_and_starts_after_receipt():
    src = SERVER.read_text()
    end = src[src.index("def _end_change("):src.index("def _receipt_close_note(")]
    release = end.index("_release_lock(args)")
    assert end.index("queue_only=True") < release
    assert release < end.index("if not hold and receipt_fail is None and focused_ref")
    assert release < end.index("recorded = _record_landing(lock,")
