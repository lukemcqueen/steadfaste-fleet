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
import os
import shutil
import subprocess
import time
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


# ── Reach: pushed-but-unmerged, detached, ignored files, nested projects ──────

def _pushed(main: Path, name: str) -> Path:
    wt = _wt(main, name)
    commit(wt, f"work-{name}")
    g(wt, "push", "-q", "origin", name)
    return wt


def _sweep(main: Path, tmp_path: Path, **over):
    mod = _load()
    mod.IDLE_PUSHED_SECONDS = 0
    mod.ARCHIVE_ROOT = tmp_path / "archive"
    for key, value in over.items():
        setattr(mod, key, value)
    return mod.sweep_repo(main, True)


def _ignore(main: Path, *patterns: str) -> None:
    commit(main, ".gitignore", "".join(p + "\n" for p in patterns))
    g(main, "push", "-q", "origin", "main")


def test_pushed_unmerged_worktree_is_removed_and_its_branch_kept(repo, tmp_path):
    wt = _pushed(repo, "stacked")
    tip = g(wt, "rev-parse", "HEAD")
    _sweep(repo, tmp_path)
    assert not wt.exists()
    assert g(repo, "rev-parse", "stacked") == tip


def test_pushed_unmerged_worktree_waits_longer_than_a_landed_one(repo, tmp_path):
    wt = _pushed(repo, "today")
    report = _sweep(repo, tmp_path, IDLE_PUSHED_SECONDS=24 * 3600)
    assert wt.exists() and any("used within the last 24h" in k for k in report["kept"])


def test_detached_worktree_is_removed_only_when_its_commit_is_pushed(repo, tmp_path):
    safe, unsafe = repo.parent / "det-safe", repo.parent / "det-unsafe"
    for path in (safe, unsafe):
        g(repo, "worktree", "add", "-q", "--detach", str(path))
    commit(unsafe, "only-here")
    _sweep(repo, tmp_path)
    assert not safe.exists() and unsafe.exists()


def test_ignored_files_are_archived_then_the_worktree_is_removed(repo, tmp_path):
    _ignore(repo, "configs/", "run.log")
    wt = _pushed(repo, "runs")
    (wt / "configs").mkdir()
    (wt / "configs" / "a.json").write_text('{"a": 1}\n')
    (wt / "run.log").write_text("kept evidence\n")
    report = _sweep(repo, tmp_path)
    assert not wt.exists(), report
    saved = {p.name: p.read_text() for p in (tmp_path / "archive").rglob("*") if p.is_file()}
    assert saved == {"a.json": '{"a": 1}\n', "run.log": "kept evidence\n"}


def test_ignored_files_too_large_to_archive_keep_the_worktree(repo, tmp_path):
    _ignore(repo, "ckpt/")
    wt = _pushed(repo, "big")
    (wt / "ckpt").mkdir()
    (wt / "ckpt" / "w.bin").write_bytes(b"x" * 2048)
    report = _sweep(repo, tmp_path, ARCHIVE_LIMIT=1024)
    assert wt.exists() and any("too large to archive" in k for k in report["kept"])
    assert not (tmp_path / "archive").exists()


def test_a_secret_is_never_copied_and_an_identical_copy_does_not_block(repo, tmp_path):
    _ignore(repo, ".env")
    (repo / ".env").write_text("K=main\n")
    same, differs = _pushed(repo, "same"), _pushed(repo, "differs")
    (same / ".env").write_text("K=main\n")
    (differs / ".env").write_text("K=only-here\n")
    _sweep(repo, tmp_path)
    assert not same.exists()
    assert (differs / ".env").read_text() == "K=only-here\n"
    assert not (tmp_path / "archive").exists()


def test_report_mode_archives_nothing(repo, tmp_path):
    _ignore(repo, "run.log")
    wt = _pushed(repo, "dry")
    (wt / "run.log").write_text("x\n")
    mod = _load()
    mod.IDLE_PUSHED_SECONDS, mod.ARCHIVE_ROOT = 0, tmp_path / "archive"
    report = mod.sweep_repo(repo, False)
    assert wt.exists() and report["worktrees"] and not (tmp_path / "archive").exists()


def test_checkouts_are_found_nested_and_unreadable_entries_skipped(tmp_path, monkeypatch):
    for rel in ("Developer/AI/model", "Library/x", ".cache/y", "a/node_modules/b", "locked/z"):
        (tmp_path / rel / ".git").mkdir(parents=True)
    real = Path.is_dir

    def is_dir(self):
        if self.parent.name == "locked":
            raise PermissionError(13, "denied")
        return real(self)

    monkeypatch.setattr(Path, "is_dir", is_dir)
    assert _load().find_checkouts(tmp_path) == [tmp_path / "Developer" / "AI" / "model"]


def test_only_the_fleet_repo_is_swept_automatically():
    """Agents in other repos remove their own worktrees (operator, 2026-12-10)."""
    wrapper = (REPO / "ops" / "scripts" / "agent" / "agent-worktree-cleanup.sh").read_text()
    update = (REPO / "ops" / "scripts" / "fleet-update.sh").read_text()
    for text in (wrapper, update, SCRIPT.read_text()):
        assert "--discover" not in text
    assert '--repo "$HOME/steadfaste-fleet"' in wrapper
    assert '--repo "$CANONICAL_REPO"' in update
    manifest = (REPO / "ops" / "install" / "cron-manifest.yaml").read_text()
    assert "agent-worktree-cleanup" in manifest  # the hourly trigger


def test_the_hourly_job_lands_work_nobody_landed_even_when_the_disk_cleanup_fails(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    log = tmp_path / "log"
    for name, rc in (("agent-janitor.py", 0), ("disk-cleanup.py", 3), ("fleet-land.py", 0)):
        (scripts / name).write_text(f"import sys\nopen({str(log)!r}, 'a').write({name!r} + ' ' + sys.argv[1] + "
                                    f"chr(10))\nsys.exit({rc})\n")
    wrapper = REPO / "ops" / "scripts" / "agent" / "agent-worktree-cleanup.sh"
    done = subprocess.run(["bash", str(wrapper)], env={**os.environ, "FLEET_DEPLOY_HOME": str(tmp_path)})
    assert log.read_text().splitlines()[-1] == "fleet-land.py sweep"
    assert done.returncode == 3  # the failed cleanup is still reported


# ── Stalled work is named, never removed (2026-12-30) ─────────────────────────
# A finished-looking branch sat unmerged and unpushed for six days; the hourly
# --quiet run kept it and said nothing.

def _age(wt: Path, days: float, *files: str) -> None:
    gitdir = Path(g(wt, "rev-parse", "--absolute-git-dir"))
    then = time.time() - days * 86400
    for mark in (wt / ".git", gitdir / "HEAD", gitdir / "logs" / "HEAD",
                 *(wt / f for f in files)):
        os.utime(mark, (then, then))


def test_stalled_unmerged_worktree_is_named_in_a_quiet_run_and_kept(repo, capsys):
    wt = _wt(repo, "forgotten")
    commit(wt, "feature")
    _age(wt, 6.5)
    g(wt, "status")  # a look at the tree must not reset its age
    assert run(repo, "--apply") == 0
    out = capsys.readouterr().out
    assert "STALLED" in out and str(wt) in out and "6 day(s)" in out
    assert wt.exists() and "forgotten" in _branches(repo)


def test_recent_unmerged_worktree_is_not_called_stalled(repo, capsys):
    commit(_wt(repo, "active"), "feature")
    run(repo, "--apply")
    assert "STALLED" not in capsys.readouterr().out


def test_uncommitted_work_is_stalled_only_when_its_files_are_old(repo, capsys):
    wt = _wt(repo, "edited")
    (wt / "draft file.txt").write_text("work\n")
    _age(wt, 3)
    run(repo, "--apply")
    assert "STALLED" not in capsys.readouterr().out  # edited just now
    _age(wt, 3, "draft file.txt")
    run(repo, "--apply")
    assert "STALLED" in capsys.readouterr().out
    assert (wt / "draft file.txt").exists()


def test_edit_inside_a_new_folder_counts_as_activity(repo, capsys):
    wt = _wt(repo, "newdir")
    (wt / "pkg").mkdir()
    (wt / "pkg" / "a.py").write_text("x\n")
    _age(wt, 3, "pkg")  # the folder looks old; the file in it was just edited
    run(repo, "--apply")
    assert "STALLED" not in capsys.readouterr().out
    _age(wt, 3, "pkg", "pkg/a.py")
    run(repo, "--apply")
    assert "STALLED" in capsys.readouterr().out
