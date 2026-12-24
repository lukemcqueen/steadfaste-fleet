"""The push hook judges the commits being PUSHED, whatever the local branch is called.

The whole hook runs against a throwaway HOME, repo and bare remote.
"""

import json
import os
import subprocess
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[1] / "ops" / "scripts" / "pre-push-pull"
ZERO = "0" * 40


class Sandbox:
    def __init__(self, tmp, name="proj"):
        self.home = tmp / "home"
        hooks = self.home / ".steadfaste-fleet" / "hooks"
        self.state = self.home / ".steadfaste-fleet" / "state"
        hooks.mkdir(parents=True)
        self.state.mkdir()
        for hook in ("pre-commit", "post-commit", "post-merge"):
            (hooks / hook).write_text("#!/bin/sh\n")
        self.repo = self.home / name
        self.env = dict(os.environ, HOME=str(self.home), GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="t", GIT_COMMITTER_NAME="t",
                        GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_EMAIL="t@example.com")
        self.env.pop("GOVERNANCE_STATE_DIR", None)
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(tmp / "origin.git")],
                       env=self.env, check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], env=self.env, check=True)
        self.git("remote", "add", "origin", str(tmp / "origin.git"))
        self.base = self.commit("README.md", "hello\n")
        self.git("push", "-q", "origin", "main")
        # set after the seeding push, so that push runs no hook
        self.git("config", "core.hooksPath", str(hooks))

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, name, text):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        self.git("add", name)
        self.git("commit", "-q", "-m", f"add {name}")
        return self.git("rev-parse", "HEAD")

    def push(self, local_ref, local_sha, remote_ref="refs/heads/main", remote_sha=None):
        line = f"{local_ref} {local_sha} {remote_ref} {remote_sha or self.base}\n"
        done = subprocess.run(["bash", str(HOOK), "origin", "url"], cwd=self.repo, env=self.env,
                              input=line, capture_output=True, text=True, timeout=60)
        return done.returncode, done.stdout + done.stderr


@pytest.fixture
def box(tmp_path):
    return Sandbox(tmp_path)


def test_a_good_push_passes(box):
    tip = box.commit("ok.py", "x = 1\n")
    rc, out = box.push("refs/heads/main", tip)
    assert rc == 0, out


@pytest.mark.parametrize("remote_ref,remote_sha", [("refs/heads/main", None), ("refs/heads/tmp", ZERO)])
def test_a_no_verify_commit_is_refused_from_any_local_branch(box, remote_ref, remote_sha):
    box.git("checkout", "-q", "-b", "feature")
    tip = box.commit("f.txt", "x\n")
    (box.state / "no-verify-commits.txt").write_text(f"{tip} t\n")
    rc, out = box.push("refs/heads/feature", tip, remote_ref, remote_sha)
    assert rc == 1 and "--no-verify" in out, out


@pytest.mark.parametrize("name,text", [("bad.py", "def broken(:\n"), ("bad.sh", "if then\n")])
def test_a_committed_syntax_error_is_refused_with_a_clean_tree(box, name, text):
    tip = box.commit(name, text)
    rc, out = box.push("refs/heads/main", tip)
    assert rc == 1 and name in out, out


def test_overwriting_commits_on_main_is_refused(box):
    theirs = box.commit("theirs.txt", "x\n")
    box.git("push", "-q", "origin", "main")
    box.git("reset", "-q", "--hard", box.base)
    mine = box.commit("mine.txt", "y\n")
    rc, out = box.push("refs/heads/main", mine, remote_sha=theirs)
    assert rc == 1 and "behind" in out, out


def test_the_receipt_gate_reads_the_pushed_ref_not_head(tmp_path):
    box = Sandbox(tmp_path, name="steadfaste-fleet")
    listing = "ops/scripts/lib/always-review-paths.txt"
    box.base = box.commit(listing, "guarded/\n")
    box.git("push", "-q", "origin", "main")
    box.git("checkout", "-q", "-b", "side")
    side = box.commit("guarded/rule.txt", "x\n")
    box.git("checkout", "-q", "main")
    (box.state / ".governance-s.json").write_text(json.dumps({"repo_slug": "steadfaste-fleet"}))
    rc, out = box.push("refs/heads/side", side)
    assert rc == 1 and "review receipt" in out, out


# ── the test receipt gate (observe mode: says what it would refuse, refuses nothing) ──

LIB = HOOK.parent / "lib"


def _deploy_validator(box, enforce=False):
    lib = box.home / ".steadfaste-fleet" / "scripts" / "lib"
    lib.mkdir(parents=True)
    text = (LIB / "test-receipt-check.py").read_text()
    if enforce:
        assert text.count('"push": False') == 1
        text = text.replace('"push": False', '"push": True')
    (lib / "test-receipt-check.py").write_text(text)
    (lib / "test-select.py").write_text((LIB / "test-select.py").read_text())


def _code_with_a_test(box):
    box.base = box.commit("tests/test_tool.py", "P = 'tool.py'\n\ndef test_t():\n    assert True\n")
    box.git("push", "-q", "--no-verify", "origin", "main")
    return box.commit("tool.py", "x = 1\n")


def test_known_bad_an_untested_push_is_reported_and_passes_in_observe_mode(box):
    _deploy_validator(box)
    tip = _code_with_a_test(box)
    rc, out = box.push("refs/heads/main", tip)
    assert rc == 0 and "[observe] no test receipt covers this range" in out, out
    log = box.state / "test-receipts" / "gate-log.jsonl"
    entry = json.loads(log.read_text().splitlines()[-1])
    assert entry["gate"] == "push" and entry["outcome"] == "would-refuse" and entry["tip"] == tip


def test_known_bad_an_untested_push_is_refused_once_the_gate_enforces(box):
    _deploy_validator(box, enforce=True)
    tip = _code_with_a_test(box)
    rc, out = box.push("refs/heads/main", tip)
    assert rc == 1 and "Push blocked: no test receipt covers this range" in out, out


def test_a_push_that_changes_nothing_a_test_reads_passes_an_enforcing_gate(box):
    _deploy_validator(box, enforce=True)
    _code_with_a_test(box)
    box.base = box.git("rev-parse", "HEAD")
    box.git("push", "-q", "--no-verify", "origin", "main")
    tip = box.commit("NOTES.md", "note\n")
    rc, out = box.push("refs/heads/main", tip)
    assert rc == 0 and "nothing a test reads" in out, out


def test_a_validator_that_cannot_run_is_reported_and_does_not_block(box):
    lib = box.home / ".steadfaste-fleet" / "scripts" / "lib"
    lib.mkdir(parents=True)
    (lib / "test-receipt-check.py").write_text("raise SystemExit(7)\n")
    tip = _code_with_a_test(box)
    rc, out = box.push("refs/heads/main", tip)
    assert rc == 0 and "the check did not run (exit 7)" in out, out


def test_known_bad_a_validator_that_crashes_with_exit_1_is_not_read_as_a_refusal(box):
    """Exit 1 is also what Python returns for an uncaught exception: no reason printed, so no verdict."""
    lib = box.home / ".steadfaste-fleet" / "scripts" / "lib"
    lib.mkdir(parents=True)
    (lib / "test-receipt-check.py").write_text("raise RuntimeError('broken validator')\n")
    tip = _code_with_a_test(box)
    rc, out = box.push("refs/heads/main", tip)
    assert rc == 0 and "the check did not run (exit 1)" in out and "Push blocked" not in out, out


def test_known_bad_a_tip_with_no_merge_base_is_said_not_skipped_in_silence(box):
    _deploy_validator(box, enforce=True)
    _code_with_a_test(box)
    box.git("checkout", "-q", "--orphan", "island")
    tip = box.commit("island.py", "x = 1\n")
    rc, out = box.push("refs/heads/island", tip)
    assert "test receipt: not checked for " + tip[:12] in out, out
