"""A stale AGENTS.md fails the doctor only for the repo being checked.

Operator 2026-12-22: another repo's doc freshness must not block this repo's push.
check_dev_repo_agents walks dev repos under HOME; it reports a stale AGENTS.md as
FAIL only when that repo is the one being checked, else as a WARN naming it.
"""
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "ops" / "scripts" / "manage"))

from fleet_doctor import checks  # noqa: E402
from fleet_doctor.results import Results  # noqa: E402


def _git(repo, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=env)


@pytest.fixture()
def home(tmp_path, monkeypatch):
    fleet = tmp_path / "fleet"
    fleet.mkdir()
    monkeypatch.setattr(checks, "HOME", tmp_path)
    monkeypatch.setattr(checks, "FLEET_REPO", fleet)
    repo = tmp_path / "devrepo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "AGENTS.md").write_text("old\n")
    (repo / "x.txt").write_text("x\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    old = time.time() - 5 * 86400  # AGENTS.md older than the latest commit
    os.utime(repo / "AGENTS.md", (old, old))
    return repo


def _entry(res):
    return next(c for c in res.checks if c["name"] == "AGENTS.md (devrepo)")


def test_other_repos_stale_agents_md_is_a_warning(home, monkeypatch):
    monkeypatch.setenv("FLEET_DOCTOR_REPO_SLUG", "steadfaste-fleet")
    res = Results()
    checks.check_dev_repo_agents(res)
    assert _entry(res)["status"] == "WARN"
    assert not [c for c in res.checks if c["status"] == "FAIL"]


def test_this_repos_stale_agents_md_still_fails(home, monkeypatch):
    monkeypatch.setenv("FLEET_DOCTOR_REPO_SLUG", "devrepo")
    res = Results()
    checks.check_dev_repo_agents(res)
    assert _entry(res)["status"] == "FAIL"


def test_fresh_agents_md_is_clean(home, monkeypatch):
    monkeypatch.setenv("FLEET_DOCTOR_REPO_SLUG", "devrepo")
    now = time.time()
    os.utime(home / "AGENTS.md", (now, now))
    res = Results()
    checks.check_dev_repo_agents(res)
    assert not [c for c in res.checks
                if c["name"] == "AGENTS.md (devrepo)" and c["status"] in ("FAIL", "WARN")]
