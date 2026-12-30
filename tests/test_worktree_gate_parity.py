#!/usr/bin/env python3
"""A linked worktree of the fleet repo is gated exactly like its main checkout."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
HOOKS = ["ops/scripts/pre-push-pull", "ops/scripts/pre-commit-score",
         "ops/scripts/pre-commit-doc-audit.sh"]


def _helper(rel: str) -> str:
    text = (REPO / rel).read_text(encoding="utf-8")
    found = re.search(r"# BEGIN worktree-identity.*?# END worktree-identity\n", text, re.S)
    assert found, rel
    return found.group(0)


def test_every_hook_uses_the_same_identity_helper():
    assert len({_helper(rel) for rel in HOOKS}) == 1


def test_no_hook_decides_fleet_identity_by_checkout_path():
    for rel in HOOKS:
        text = (REPO / rel).read_text(encoding="utf-8")
        assert not re.search(r'(_REPO_TOP|REPO_ROOT|_DOGFOOD_TOPLEVEL|show-toplevel[^\n]*)"? == '
                             r'"(\$FLEET_REPO_TOP|\$\{HOME\}/steadfaste-fleet)"', text), rel


def _git(cwd: Path, home: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), "-c", "user.email=a@b.c", "-c", "user.name=t",
                    "-c", f"core.hooksPath={home}/nohooks", *args],
                   check=True, capture_output=True)


@pytest.fixture()
def home(tmp_path):
    for name in ("steadfaste-fleet", "other"):
        repo = tmp_path / name
        repo.mkdir()
        _git(repo, tmp_path, "init", "-q")
        _git(repo, tmp_path, "config", "core.hooksPath", str(tmp_path / ".steadfaste-fleet" / "hooks"))
        _git(repo, tmp_path, "commit", "-q", "--allow-empty", "-m", "seed")
        _git(repo, tmp_path, "worktree", "add", "-q", "-b", "side", str(tmp_path / f"{name}-wt"))
    (tmp_path / ".steadfaste-fleet" / "hooks").mkdir(parents=True)
    for name in ("pre-commit", "pre-push", "post-commit", "commit-msg", "post-merge"):
        stub = tmp_path / ".steadfaste-fleet" / "hooks" / name
        stub.write_text("#!/bin/sh\n")
        stub.chmod(0o755)
    return tmp_path


@pytest.mark.parametrize("where,is_fleet,slug", [
    ("steadfaste-fleet", "1", "steadfaste-fleet"),
    ("steadfaste-fleet-wt", "1", "steadfaste-fleet"),
    ("other", "0", "other"),
    ("other-wt", "0", "other"),
])
def test_identity_from_checkout_and_worktree(home, where, is_fleet, slug):
    script = _helper(HOOKS[0]) + 'echo "$_IS_FLEET $(basename "$_MAIN_CHECKOUT")"\n'
    env = {**os.environ, "HOME": str(home)}
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"):
        env.pop(key, None)
    out = subprocess.run(["bash", "-c", script], cwd=home / where, env=env,
                         capture_output=True, text=True, check=True).stdout.split()
    assert out == [is_fleet, slug]


def _push_hook(home: Path, where: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "HOME": str(home), "GOVERNANCE_STATE_DIR": str(home / "state")}
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"):
        env.pop(key, None)
    return subprocess.run(["bash", str(REPO / HOOKS[0])], cwd=home / where, env=env,
                          input="", capture_output=True, text=True, timeout=120)


@pytest.mark.parametrize("where", ["steadfaste-fleet", "steadfaste-fleet-wt"])
def test_push_without_a_lock_is_refused_from_either_tree(home, where):
    run = _push_hook(home, where)
    assert run.returncode == 1 and "no active governance lock" in run.stdout, run.stdout + run.stderr
    (home / "state").mkdir()
    (home / "state" / ".governance-s.json").write_text('{"repo_slug": "steadfaste-fleet"}')
    assert "no active governance lock" not in _push_hook(home, where).stdout


def test_unrelated_worktree_is_not_gated(home):
    assert "no active governance lock" not in _push_hook(home, "other-wt").stdout


def test_governance_server_names_a_worktree_after_its_main_checkout(home):
    pytest.importorskip("mcp")
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "loopgov_wt", REPO / "mcp-servers" / "loop-gov-mcp.py")
    srv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(srv)
    for where in ("steadfaste-fleet", "steadfaste-fleet-wt"):
        assert srv._repo_name(home / where) == "steadfaste-fleet"
        assert srv._derive_slug({"repo_path": str(home / where)}) == "steadfaste-fleet"
    # the receipt and review still read the worktree itself, not the main checkout
    assert srv._session_repo_path({"repo_path": str(home / "steadfaste-fleet-wt")}) \
        == home / "steadfaste-fleet-wt"


def test_one_sessions_lock_never_blocks_or_releases_anothers(tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "loopgov_two", REPO / "mcp-servers" / "loop-gov-mcp.py")
    srv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(srv)
    monkeypatch.setattr(srv, "GOVERNANCE_STATE_DIR", tmp_path)
    srv._session_lock_path("sess_a").write_text('{"repo_slug": "steadfaste-fleet"}')
    monkeypatch.setattr(srv, "get_session_id", lambda args=None: "sess_b")
    assert srv._read_lock({}) is None   # begin_change for B sees no conflict


def test_a_hook_environment_cannot_reach_the_real_repo(tmp_path):
    """conftest drops git's location variables, so fixtures stay in their temp repos."""
    probe = tmp_path / "test_probe.py"
    probe.write_text("import os\ndef test_x():\n    assert 'GIT_DIR' not in os.environ\n")
    (tmp_path / "conftest.py").write_text((REPO / "tests" / "conftest.py").read_text())
    run = subprocess.run([sys.executable, "-m", "pytest", str(probe), "-q", "-p", "no:warnings"],
                         cwd=tmp_path, env={**os.environ, "GIT_DIR": str(REPO / ".git"),
                              "PYTHONPATH": str(REPO / "tests" / "plugins")},      # what conftest.py imports
                         capture_output=True, text=True)
    assert run.returncode == 0, run.stdout + run.stderr
