#!/usr/bin/env python3
"""Regression test: the receipt writer must RESOLVE the lock.

    python3 tests/test_review_receipt_writer.py     # exit 0 = pass

Guards the root cause of 2026-10-07: _write_review_receipt called
_read_lock(None). _read_lock resolves the session from the tool-call ARGS, so
with None it returns None, the writer bailed at its next check, and NO receipt
was ever written - leaving the pre-push receipt gate unsatisfiable while every
code path read correctly.

The lock, the state dir and the repo it names are all throwaway, so running this
cannot mint a real authorisation for a real range.
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SERVER = REPO / "mcp-servers/loop-gov-mcp.py"
SID = "sess_receipt_writer_test"
failures = []


def check(name, got, want):
    ok = got == want
    print(f"{'PASS' if ok else 'FAIL'}  {name}: got={got!r} want={want!r}")
    if not ok:
        failures.append(name)


def git(repo, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo, env=env, capture_output=True, text=True, check=True).stdout.strip()


def make_repo(tmp):
    """Two commits and no remote, so the writer takes the first one as the base."""
    repo, no_hooks = tmp / "repo", tmp / "no-hooks"
    repo.mkdir()
    no_hooks.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "core.hooksPath", str(no_hooks))
    shas = []
    for n in (1, 2):
        (repo / "a.txt").write_text(f"{n}\n")
        git(repo, "add", "a.txt")
        git(repo, "commit", "-qm", f"commit {n}")
        shas.append(git(repo, "rev-parse", "HEAD"))
    assert shas[0] != shas[1], "the fixture commits did not land"
    return repo, shas


def main():
    spec = importlib.util.spec_from_file_location("writer_under_test", str(SERVER))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)

    tmp = Path(tempfile.mkdtemp(prefix="receipt-writer-"))
    state = tmp / "state"
    state.mkdir()
    real_state = m.GOVERNANCE_STATE_DIR
    try:
        repo, (seed, head) = make_repo(tmp)
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        (state / f".governance-{SID}.json").write_text(json.dumps({
            "task_id": "receipt-writer-test", "session_id": SID, "status": "executing",
            "ttl_seconds": 3600, "started_at": now, "heartbeat_at": now,
            "repo_path": str(repo), "repo_slug": "steadfaste-fleet"}))
        m.GOVERNANCE_STATE_DIR = state

        # 1. THE BUG: without args the lock is unresolvable, and nothing is written.
        check("_read_lock(None) cannot resolve a session (the bug)", m._read_lock(None), None)
        m._write_review_receipt("regression-test", None)
        check("no args, no receipt", len(list(state.glob(".reviewed-*.json"))), 0)

        # 2. with args it resolves - which is what the fix relies on.
        check("_read_lock(args) resolves the lock",
              bool(m._read_lock({"session_id": SID})), True)

        # 3. end to end: the writer produces a bound receipt when given args.
        m._write_review_receipt("regression-test", {"session_id": SID})
        made = sorted(state.glob(".reviewed-*.json"))
        check("writer emits a receipt when given args", len(made), 1)
        if made:
            d = json.loads(made[0].read_text())
            check("receipt is bound to HEAD", d.get("tip_sha"), head)
            check("receipt records the base", d.get("base_sha"), seed)
            check("receipt verdict is CLEAN", d.get("verdict"), "CLEAN")
            check("receipt carries the repo slug", d.get("repo_slug"), "steadfaste-fleet")
    finally:
        m.GOVERNANCE_STATE_DIR = real_state
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if failures:
        print(f"RESULT: FAIL ({len(failures)}): {failures}")
        return 1
    print("RESULT: ALL PASS - the writer resolves the lock and emits a bound receipt")
    return 0


def test_the_writer_resolves_the_lock_and_binds_the_receipt(script_sandbox):
    failures.clear()
    assert main() == 0, "see the FAIL lines in the captured output"


if __name__ == "__main__":
    sys.exit(main())
