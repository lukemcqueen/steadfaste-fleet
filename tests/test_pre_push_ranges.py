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
