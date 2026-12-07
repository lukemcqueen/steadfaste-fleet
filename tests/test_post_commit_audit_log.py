"""post-commit-audit logs a --no-verify commit even when its subject has an apostrophe or ends in
a backslash (values used to be spliced into Python source, which broke silently under `|| true`).
Runs the LIVE hook in a temp repo with HOME pointed at a temp dir. Cycle 11598."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
HOOK = REPO / "ops" / "scripts" / "post-commit-audit"


def test_logs_awkward_subject(tmp_path):
    home = tmp_path / "home"
    (home / ".steadfaste-fleet" / "state").mkdir(parents=True)
    repo = tmp_path / "r"
    env = {**os.environ, "HOME": str(home), "GIT_CONFIG_GLOBAL": "/dev/null"}
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, env=env)
    subj = "fix: Luke's thing \\"
    for cmd in (["git", "config", "user.email", "t@t"], ["git", "config", "user.name", "t"]):
        subprocess.run(cmd, cwd=repo, check=True, env=env)
    (repo / "f").write_text("x")
    subprocess.run(["git", "add", "f"], cwd=repo, check=True, env=env)
    subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", subj],
                   cwd=repo, check=True, env=env)
    # no .git/.pre-commit-ran sentinel → the hook treats this commit as --no-verify
    subprocess.run(["bash", str(HOOK)], cwd=repo, env=env, capture_output=True, text=True)
    log = json.loads((home / ".steadfaste-fleet" / "state" / "no-verify-log.json").read_text())
    assert log[-1]["message"] == subj, log[-1]
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True,
                          text=True, env=env).stdout.strip()
    assert log[-1]["commit"].startswith(head[:7])


def _skipped_commit(tmp_path, subject="s"):
    home = tmp_path / "home"
    (home / ".steadfaste-fleet" / "state").mkdir(parents=True, exist_ok=True)
    repo = tmp_path / "r"
    env = {**os.environ, "HOME": str(home), "GIT_CONFIG_GLOBAL": "/dev/null"}
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, env=env)
    for cmd in (["git", "config", "user.email", "t@t"], ["git", "config", "user.name", "t"]):
        subprocess.run(cmd, cwd=repo, check=True, env=env)
    (repo / "f").write_text("x")
    subprocess.run(["git", "add", "f"], cwd=repo, check=True, env=env)
    subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "commit", "-q", "-m", subject],
                   cwd=repo, check=True, env=env)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True,
                          text=True, env=env).stdout.strip()
    return home, repo, env, head


def test_corrupt_log_is_moved_aside_and_hash_recorded(tmp_path):
    """ADV-11598-58: an unreadable log is preserved (moved aside), never overwritten, and the
    hash always lands in the append-only plain list pre-push reads."""
    home, repo, env, head = _skipped_commit(tmp_path)
    state = home / ".steadfaste-fleet" / "state"
    (state / "no-verify-log.json").write_text('[{"commit": "' + "a" * 40 + '"')
    subprocess.run(["bash", str(HOOK)], cwd=repo, env=env, capture_output=True, text=True)
    aside = list(state.glob("no-verify-log.json.corrupt-*"))
    assert aside and "a" * 40 in aside[0].read_text()
    assert head in (state / "no-verify-commits.txt").read_text()
    assert json.loads((state / "no-verify-log.json").read_text())[-1]["commit"] == head


def test_corrupt_log_that_cannot_be_moved_is_left_untouched(tmp_path):
    """ADV-11598-69: when the corrupt log cannot be moved aside (read-only state dir), it is
    not overwritten; the hash still reaches the plain list and the failure is reported."""
    home, repo, env, head = _skipped_commit(tmp_path)
    state = home / ".steadfaste-fleet" / "state"
    corrupt = '[{"commit": "' + "b" * 40 + '"'
    (state / "no-verify-log.json").write_text(corrupt)
    (state / "no-verify-commits.txt").write_text("")
    state.chmod(0o555)
    try:
        p = subprocess.run(["bash", str(HOOK)], cwd=repo, env=env, capture_output=True, text=True)
    finally:
        state.chmod(0o755)
    assert (state / "no-verify-log.json").read_text() == corrupt
    assert not list(state.glob("no-verify-log.json.corrupt-*"))
    assert head in (state / "no-verify-commits.txt").read_text()
    assert "could not be moved aside" in p.stderr
