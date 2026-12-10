#!/usr/bin/env python3
"""agent-janitor removes only what is provably landed or dead (2026-12-03).

Each case builds a throwaway origin + clone, so nothing touches a real repo.
The safety contract under test:
  * landed (ff, merge or squash) + clean  -> worktree removed, branch deleted
  * fresh branch with no commits          -> KEPT (work about to start)
  * uncommitted / untracked changes       -> KEPT
  * commits not on origin/main            -> KEPT
  * dead registration (dir deleted)       -> pruned
  * report mode                           -> changes nothing

Run: ~/.steadfaste-fleet/venv/bin/python -m pytest tests/test_agent_janitor.py -q
"""
from __future__ import annotations

import importlib.util
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "ops" / "scripts" / "manage" / "agent-janitor.py"


def _load():
    spec = importlib.util.spec_from_file_location("agent_janitor_t", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.IDLE_SECONDS = 0  # fixtures are seconds old; the idle rule has its own test
    return mod


def g(cwd: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout.strip()


def commit(cwd: Path, name: str, text: str = "x\n") -> None:
    (cwd / name).write_text(text)
    g(cwd, "add", name)
    g(cwd, "-c", "user.email=a@b.c", "-c", "user.name=t", "commit", "-q", "-m", name)


@pytest.fixture()
def repo(tmp_path, monkeypatch):
    tmp_path = tmp_path.resolve()
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    main = tmp_path / "fleet"
    subprocess.run(["git", "clone", "-q", str(origin), str(main)], check=True,
                   capture_output=True)
    g(main, "checkout", "-q", "-b", "main")
    g(main, "config", "core.hooksPath", str(tmp_path / "nohooks"))
    commit(main, "seed")
    g(main, "push", "-q", "-u", "origin", "main")
    monkeypatch.chdir(tmp_path)
    return main


def _wt(main: Path, name: str) -> Path:
    path = main.parent / f"fleet-wt-{name}"
    g(main, "worktree", "add", "-q", "-b", name, str(path))
    return path


def _land_ff(main: Path, branch: str) -> None:
    g(main, "merge", "-q", "--ff-only", branch)
    g(main, "push", "-q", "origin", "main")


def _branches(main: Path) -> set:
    return set(g(main, "for-each-ref", "--format=%(refname:short)", "refs/heads").split())


def run(main: Path, *extra: str) -> int:
    return _load().main(["--repo", str(main), "--no-tasks", "--quiet", *extra])


def test_landed_ff_worktree_is_removed_with_its_branch(repo):
    wt = _wt(repo, "done")
    commit(wt, "feature")
    _land_ff(repo, "done")
    run(repo, "--apply")
    assert not wt.exists()
    assert "done" not in _branches(repo)


def test_squash_landed_branch_is_deleted(repo):
    g(repo, "checkout", "-q", "-b", "sq")
    commit(repo, "a.txt", "a\n")
    g(repo, "checkout", "-q", "main")
    g(repo, "merge", "-q", "--squash", "sq")
    g(repo, "-c", "user.email=a@b.c", "-c", "user.name=t", "commit", "-q", "-m", "squash")
    g(repo, "push", "-q", "origin", "main")
    run(repo, "--apply")
    assert "sq" not in _branches(repo)


def test_fresh_branch_with_no_commits_is_kept(repo):
    wt = _wt(repo, "fresh")
    run(repo, "--apply")
    assert wt.exists() and "fresh" in _branches(repo)


def test_dirty_landed_worktree_is_kept(repo):
    wt = _wt(repo, "dirty")
    commit(wt, "feature")
    _land_ff(repo, "dirty")
    (wt / "scratch.txt").write_text("untracked work\n")
    run(repo, "--apply")
    assert wt.exists() and (wt / "scratch.txt").exists()
    assert "dirty" in _branches(repo)


def test_unlanded_work_is_kept(repo):
    wt = _wt(repo, "wip")
    commit(wt, "feature")
    g(repo, "branch", "loose")
    g(repo, "checkout", "-q", "loose")
    commit(repo, "loose-commit")
    g(repo, "checkout", "-q", "main")
    run(repo, "--apply")
    assert wt.exists() and {"wip", "loose"} <= _branches(repo)


def test_dead_registration_is_pruned(repo):
    wt = _wt(repo, "gone")
    shutil.rmtree(wt)
    assert "prunable" in g(repo, "worktree", "list", "--porcelain")
    run(repo, "--apply")
    assert "prunable" not in g(repo, "worktree", "list", "--porcelain")


def test_report_mode_changes_nothing_and_strict_flags_leftovers(repo):
    wt = _wt(repo, "done")
    commit(wt, "feature")
    _land_ff(repo, "done")
    before = (_branches(repo), g(repo, "worktree", "list"))
    assert run(repo) == 0
    assert (_branches(repo), g(repo, "worktree", "list")) == before
    assert run(repo, "--strict") == 1
    run(repo, "--apply")
    assert run(repo, "--strict") == 0


def test_main_checkout_and_current_dir_are_never_removed(repo, monkeypatch):
    wt = _wt(repo, "here")
    commit(wt, "feature")
    _land_ff(repo, "here")
    monkeypatch.chdir(wt)
    run(repo, "--apply")
    assert wt.exists() and repo.exists()


def test_multi_commit_squash_is_kept_not_deleted(repo):
    """ADV-11129-1: a squash of SEVERAL commits is not patch-identical to any of
    them, so `git cherry` shows '+' and the branch is KEPT (conservative)."""
    g(repo, "checkout", "-q", "-b", "sq2")
    commit(repo, "a.txt", "a\n")
    commit(repo, "b.txt", "b\n")
    g(repo, "checkout", "-q", "main")
    g(repo, "merge", "-q", "--squash", "sq2")
    g(repo, "-c", "user.email=a@b.c", "-c", "user.name=t", "commit", "-q", "-m", "squash2")
    g(repo, "push", "-q", "origin", "main")
    run(repo, "--apply")
    assert "sq2" in _branches(repo)


def test_untracked_file_appearing_after_the_check_is_never_deleted(repo, monkeypatch):
    """ADV-11129-2: the race window between the clean check and the remove. Force
    the check to report clean, then the worktree holds an untracked file: git's
    own `worktree remove` (no --force) must refuse, and the file must survive."""
    wt = _wt(repo, "race")
    commit(wt, "feature")
    _land_ff(repo, "race")
    (wt / "late.txt").write_text("written after the check\n")
    mod = _load()
    real_out = mod._out

    def blind_status(path, *args):
        if args[:2] == ("status", "--porcelain"):
            return ""  # the check saw a clean tree
        return real_out(path, *args)

    monkeypatch.setattr(mod, "_out", blind_status)
    mod.main(["--repo", str(repo), "--no-tasks", "--quiet", "--apply"])
    assert (wt / "late.txt").read_text() == "written after the check\n"
    # Discriminates: with `--force` added to the janitor's remove this test FAILS
    # (mutation probe, 2026-12-03, recorded in the cycle 11129 review material).


def test_recently_used_worktree_is_kept(repo):
    wt = _wt(repo, "busy")
    commit(wt, "done")
    _land_ff(repo, "busy")
    g(repo, "push", "-q", "origin", "main")
    mod = _load()
    report = mod.sweep_repo(repo, True, idle=3600)
    assert wt.exists() and any("used within" in k for k in report["kept"])


def test_ignored_env_file_is_never_deleted_but_caches_are_fine(repo):
    commit(repo, ".gitignore", ".env\n__pycache__/\n")
    g(repo, "push", "-q", "origin", "main")
    keep, drop = _wt(repo, "secrets"), _wt(repo, "caches")
    for wt, name in ((keep, "secrets"), (drop, "caches")):
        commit(wt, f"work-{name}")
        g(repo, "merge", "-q", "--no-edit", name)
    g(repo, "push", "-q", "origin", "main")
    (keep / ".env").write_text("K=v\n")
    (drop / "__pycache__").mkdir()
    (drop / "__pycache__" / "a.pyc").write_text("x")
    _load().sweep_repo(repo, True)
    assert (keep / ".env").exists()
    assert not drop.exists()


def test_worktree_with_a_process_inside_is_kept(repo):
    wt = _wt(repo, "inuse")
    commit(wt, "done")
    _land_ff(repo, "inuse")
    g(repo, "push", "-q", "origin", "main")
    proc = subprocess.Popen(["sleep", "30"], cwd=wt)
    try:
        _load().sweep_repo(repo, True)
        assert wt.exists()
    finally:
        proc.kill()
        proc.wait()


def test_discover_finds_only_fleet_managed_main_checkouts(tmp_path, monkeypatch):
    for name, marker, git in (("managed", True, True), ("plain", False, True), ("nogit", True, False)):
        (tmp_path / name).mkdir()
        if marker:
            (tmp_path / name / ".steadfaste-fleet").mkdir()
        if git:
            (tmp_path / name / ".git").mkdir()
    mod = _load()
    monkeypatch.setattr(mod, "HOME", tmp_path)
    assert mod.discover_repos() == [tmp_path / "managed"]


def test_discover_skips_an_unreadable_home_entry(tmp_path, monkeypatch):
    mod = _load()
    good = tmp_path / "proj"
    (good / ".git").mkdir(parents=True)
    (good / ".steadfaste-fleet").mkdir()
    (tmp_path / "locked").mkdir()
    real = Path.is_dir

    def is_dir(self):
        if self.parent.name == "locked":
            raise PermissionError(13, "denied")
        return real(self)

    monkeypatch.setattr(mod, "HOME", tmp_path)
    monkeypatch.setattr(Path, "is_dir", is_dir)
    assert mod.discover_repos() == [good]
