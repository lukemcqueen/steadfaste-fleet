#!/usr/bin/env python3
"""agent-janitor — agents clean up after themselves, mechanically.

WHY (2026-12-03 friction review): cleanup was a RULE agents had to remember —
"No dangling leftovers — DECIDE" appears in the close-out skills and was echoed
hundreds of times in 60 days of Hermes history — and every leftover cost a turn
of judgement. What actually accumulated was mechanical:

  * dead worktree registrations (a removed directory, e.g. a pytest tmp tree,
    stays listed as `prunable` in the main repo forever);
  * linked worktrees + branches whose work already LANDED on origin/main;
  * local branches that landed (fast-forward, merge, or squash);
  * this agent's OWN task slices handed out and never started (15 titus
    slices sat assigned-and-unstarted from 2026-10-20 — the live failure of
    tests/test_task_queue_evidence.py).

Every action is safe by construction — it removes only what is provably landed
or provably dead, never uncommitted work:

  worktree  removed only when: linked (never the main checkout), not locked, not
            the cwd, `git status --porcelain` EMPTY (no untracked files either),
            its branch LANDED (below), untouched for 2h, no process working in
            it, and no ignored files other than build caches (removal would
            delete a local .env).
  branch    deleted only when not checked out anywhere and LANDED.
  LANDED    the branch has at least one commit of its own AND every one of them
            is on origin/main — by ancestry (ff/merge) or patch-identity
            (`git cherry` all "-": a rebase, or a squash of ONE commit). A
            squash of SEVERAL commits is not patch-identical to any of them, so
            that branch is KEPT (conservative; listed, never deleted). A fresh
            branch with no commits yet is NEVER "landed": that is work about to
            start. For a branch fully reachable from main the test is "tip
            differs from the oldest reflog entry", so a branch whose commits were
            reverted back to its creation point is also KEPT (conservative).
  tasks     only slices this agent CREATED (the DB function enforces it too),
            pending + assigned + unchanged for --stale-days. Report-only unless
            --release-stale-tasks is passed: putting old work back in the shared
            pool is a decision, not housekeeping.

Concurrency (two sessions, or a sync and an agent, at once): every git action
is one git command that either applies or fails — `worktree remove` refuses a
dirty or missing tree, `branch -D` of an already-deleted branch fails — and a
failure is reported, never retried or forced. A worktree that gains changes
between the check and the remove is refused by git itself (no --force is ever
passed; `git worktree remove` without it refuses untracked files too, pinned
by tests/test_agent_janitor.py). Task release goes through tasks.unclaim_slice() (only the creator's
own slices; one atomic UPDATE). That function ALSO releases `in_progress`
work, so the janitor re-reads the slice's status immediately before each
release and skips anything no longer pending; the remaining window (a start
landing between that re-read and the UPDATE) is milliseconds wide and only
ever concerns this agent's own slice — a known, stated gap.

Absent pieces: a repo path that is not a checkout is reported and skipped; no
origin/main means nothing can be proven landed, so nothing is removed; no
task-db.py / no reachable store prints "task queue NOT checked" — never a
traceback. Runs on Linux and macOS (git + Python 3.10+, no GNU-only tools).

Usage:
  agent-janitor.py                 # report (default, read-only)
  agent-janitor.py --apply         # do the git cleanup (worktrees, branches, prune)
  agent-janitor.py --apply --release-stale-tasks   # also release own stale hand-offs
  agent-janitor.py --repo PATH ... # repos to sweep (default ~/steadfaste-fleet)
  agent-janitor.py --discover      # plus projects under $HOME with .steadfaste-fleet/
                                   # (their landed worktrees only)
  agent-janitor.py --json          # machine-readable report

Exit: 0 always in report/apply mode (a janitor never blocks a deploy);
      --strict exits 1 when anything is left to clean (for doctor/CI use).
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HOME = Path.home()
DEFAULT_REPOS = [HOME / "steadfaste-fleet"]
MAIN_REF = "origin/main"


def git(repo: Path, *args: str, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                          text=True, timeout=120, check=check)


def _out(repo: Path, *args: str) -> str:
    r = git(repo, *args)
    return r.stdout.strip() if r.returncode == 0 else ""


def worktrees(repo: Path) -> list[dict]:
    """`git worktree list --porcelain` as dicts (first entry = main checkout)."""
    items, cur = [], {}
    for line in _out(repo, "worktree", "list", "--porcelain").splitlines() + [""]:
        if not line:
            if cur:
                items.append(cur)
            cur = {}
            continue
        key, _, val = line.partition(" ")
        cur[key] = val or True
    return items


def landed(repo: Path, branch: str) -> bool:
    """True when the branch has >=1 own commit and all of them are on MAIN_REF."""
    own = _out(repo, "rev-list", f"{MAIN_REF}..{branch}")
    if own:  # commits not reachable from main — landed only if all are patch-equal
        cherry = _out(repo, "cherry", MAIN_REF, branch).splitlines()
        return bool(cherry) and all(c.startswith("-") for c in cherry)
    # Fully reachable from main: landed iff the branch ever had a commit of its
    # own, i.e. its tip differs from where it was created (oldest reflog entry).
    tip = _out(repo, "rev-parse", branch)
    created = _out(repo, "reflog", "show", "--format=%H", f"refs/heads/{branch}").splitlines()
    if not tip or not created:
        return False  # no reflog → cannot tell a fresh branch from a landed one
    return created[-1] != tip


IDLE_SECONDS = 2 * 3600
# Ignored directories a build or test run recreates. Anything else ignored (.env,
# local data) would be destroyed by `git worktree remove`, so the tree is kept.
CACHE_NAMES = {"node_modules", "__pycache__", ".venv", "venv", "dist", "build",
               "target", ".pytest_cache", ".ruff_cache", ".mypy_cache", ".DS_Store"}


def precious_ignored(path: Path) -> list[str]:
    out = _out(path, "--no-optional-locks", "status", "--porcelain", "--ignored",
               "--untracked-files=normal")
    found = []
    for line in out.splitlines():
        if not line.startswith("!! "):
            continue
        parts = [x for x in line[3:].strip('"').split("/") if x]
        if not any(x in CACHE_NAMES or x.endswith(".pyc") for x in parts):
            found.append(line[3:])
    return found


def recently_used(path: Path, idle: int) -> bool:
    """Created, committed to or staged in within `idle` seconds."""
    gitdir = _out(path, "rev-parse", "--absolute-git-dir")
    if not gitdir:
        return True  # cannot tell → keep
    marks = [path / ".git", *(Path(gitdir) / n for n in ("HEAD", "index", "logs/HEAD"))]
    newest = max((m.stat().st_mtime for m in marks if m.exists()), default=time.time())
    return time.time() - newest < idle


def process_cwds() -> list[Path] | None:
    """Working directories of this user's processes; None when unknowable."""
    proc = Path("/proc")
    if proc.is_dir():
        found = []
        for entry in proc.iterdir():
            if entry.name.isdigit():
                try:
                    found.append(Path(os.readlink(entry / "cwd")))
                except OSError:
                    pass  # another user's process, or it exited
        return found
    try:
        out = subprocess.run(["lsof", "-d", "cwd", "-Fn"], capture_output=True,
                             text=True, timeout=60).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    return [Path(ln[1:]) for ln in out.splitlines() if ln.startswith("n/")] or None


def discover_repos() -> list[Path]:
    """Fleet-managed projects: main checkouts under $HOME carrying .steadfaste-fleet/."""
    found = []
    for d in HOME.iterdir():
        try:  # an unsearchable entry (root-owned, macOS TCC) must not end the run
            if (not d.name.startswith(".") and (d / ".git").is_dir()
                    and (d / ".steadfaste-fleet").is_dir()):
                found.append(d)
        except OSError:
            continue
    return sorted(found)


def sweep_repo(repo: Path, apply: bool, branches: bool = True,
               idle: int | None = None) -> dict:
    idle = IDLE_SECONDS if idle is None else idle
    report = {"repo": str(repo), "prunable": [], "worktrees": [], "branches": [],
              "kept": [], "errors": []}
    if not (repo / ".git").exists():
        report["errors"].append("not a git checkout")
        return report
    fetched = git(repo, "fetch", "-q", "origin", "main")
    if fetched.returncode != 0:
        report["errors"].append("fetch origin main failed — using the local origin/main")
    if not _out(repo, "rev-parse", "--verify", "-q", MAIN_REF):
        report["errors"].append(f"no {MAIN_REF} — nothing can be proven landed")
        return report

    # 1. dead registrations
    dry = git(repo, "worktree", "prune", "--dry-run", "-v")
    report["prunable"] = [ln for ln in (dry.stdout + dry.stderr).splitlines() if ln.strip()]
    if apply and report["prunable"]:
        git(repo, "worktree", "prune")

    # 2. landed linked worktrees
    cwd = Path.cwd().resolve()
    wts = worktrees(repo)
    checked_out = set()
    cwds = process_cwds()
    for i, wt in enumerate(wts):
        path = Path(wt.get("worktree", ""))
        branch = str(wt.get("branch", "")).removeprefix("refs/heads/")
        if branch:
            checked_out.add(branch)
        if i == 0 or wt.get("prunable") or not branch:
            continue  # main checkout, dead dir (handled above), detached HEAD
        why = None
        if wt.get("locked"):
            why = "locked"
        elif cwd == path.resolve() or path.resolve() in cwd.parents:
            why = "current directory"
        # --no-optional-locks: a probe must not rewrite the index (that resets
        # the idle clock) or take index.lock under a working agent.
        elif (_out(path, "--no-optional-locks", "status", "--porcelain")
              or git(path, "--no-optional-locks", "status").returncode != 0):
            why = "has uncommitted or untracked changes"
        elif not landed(repo, branch):
            why = "branch not landed on origin/main"
        elif recently_used(path, idle):
            why = f"used within the last {idle // 3600}h"
        elif cwds is None:
            why = "cannot tell whether a process is using it"
        elif any(c == path.resolve() or path.resolve() in c.parents for c in cwds):
            why = "a process is working in it"
        elif keep := precious_ignored(path):
            why = f"holds ignored files that removal would delete: {', '.join(keep[:3])}"
        if why:
            report["kept"].append(f"{path} [{branch}]: {why}")
            continue
        report["worktrees"].append(f"{path} [{branch}]")
        if apply:
            r = git(repo, "worktree", "remove", str(path))
            if r.returncode != 0:
                report["errors"].append(f"worktree remove {path}: {r.stderr.strip()[:200]}")
                continue
            checked_out.discard(branch)
            git(repo, "branch", "-D", branch)
            report["branches"].append(f"{branch} (with its worktree)")

    # 3. landed local branches not checked out anywhere
    if not branches:
        return report
    for branch in _out(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").splitlines():
        if branch in ("main", "master") or branch in checked_out:
            continue
        if any(b.startswith(branch + " ") for b in report["branches"]):
            continue
        if landed(repo, branch):
            report["branches"].append(branch)
            if apply:
                r = git(repo, "branch", "-D", branch)
                if r.returncode != 0:
                    report["errors"].append(f"branch -D {branch}: {r.stderr.strip()[:200]}")
    return report


def _task_db():
    for cand in (Path(__file__).resolve().parent / "task-db.py",
                 HOME / ".steadfaste-fleet" / "scripts" / "manage" / "task-db.py",
                 HOME / "steadfaste-fleet" / "ops" / "scripts" / "manage" / "task-db.py"):
        if cand.is_file():
            spec = importlib.util.spec_from_file_location("task_db_janitor", cand)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod, cand
    return None, None


def sweep_tasks(stale_days: int, release: bool) -> dict:
    report = {"stale_handoffs": [], "released": [], "errors": []}
    try:
        td, path = _task_db()
        if td is None:
            report["errors"].append("task-db.py not found — task queue NOT checked")
            return report
        rows = td.psql(
            "SELECT id, left(regexp_replace(content, '\\s+', ' ', 'g'), 70), "
            "status_changed_at::date FROM tasks.tasks "
            "WHERE status = 'pending' AND kind = 'slice' AND assignee IS NOT NULL "
            "AND created_by = tasks.profile_of(session_user) "
            "AND status_changed_at < now() - make_interval(days => ?) "
            "ORDER BY status_changed_at;", [stale_days])
    except BaseException as exc:  # noqa: BLE001 — task-db exits on a dead store
        report["errors"].append(f"task queue NOT checked: {type(exc).__name__}: {str(exc)[:160]}")
        return report
    for line in (rows or "").splitlines():
        parts = line.split("||")
        if len(parts) < 3:
            continue
        report["stale_handoffs"].append(f"{parts[0][:8]} since {parts[2]}: {parts[1]}")
        if release:
            try:  # re-read right before releasing: started work is never released
                now = td.psql("SELECT status FROM tasks.tasks WHERE id = ?::uuid;",
                              [parts[0]]).strip()
            except BaseException as exc:  # noqa: BLE001
                report["errors"].append(f"re-check {parts[0][:8]}: {str(exc)[:120]}")
                continue
            if now != "pending":
                report["errors"].append(f"{parts[0][:8]} is now {now or 'gone'} — not released")
                continue
            r = subprocess.run(
                [sys.executable, str(path), "unclaim", parts[0], "--reason",
                 f"agent-janitor: own hand-off unstarted > {stale_days}d", "--no-notify"],
                capture_output=True, text=True, timeout=120)
            (report["released"] if r.returncode == 0 else report["errors"]).append(
                parts[0][:8] if r.returncode == 0 else f"unclaim {parts[0][:8]}: {r.stdout.strip()[-160:]}")
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apply", action="store_true", help="perform the git cleanup")
    ap.add_argument("--release-stale-tasks", action="store_true",
                    help="also release this agent's own stale hand-offs (needs --apply)")
    ap.add_argument("--stale-days", type=int, default=14)
    ap.add_argument("--repo", action="append", type=Path)
    ap.add_argument("--discover", action="store_true",
                    help="also clean landed worktrees in fleet-managed projects under $HOME")
    ap.add_argument("--no-tasks", action="store_true", help="skip the task-queue sweep")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--quiet", action="store_true", help="print only actions and errors")
    ap.add_argument("--strict", action="store_true", help="exit 1 when anything is left")
    a = ap.parse_args(argv)

    repos = [Path(os.path.expanduser(str(r))) for r in (a.repo or DEFAULT_REPOS)]
    swept = [sweep_repo(r, a.apply) for r in repos if r.exists()]
    if a.discover:
        named = {r.resolve() for r in repos}
        # Discovered projects: worktrees only. Their other branches are not ours.
        swept += [sweep_repo(r, a.apply, branches=False) for r in discover_repos()
                  if r.resolve() not in named and len(worktrees(r)) > 1]
    result = {"apply": a.apply,
              "repos": swept,
              "tasks": None if a.no_tasks else sweep_tasks(
                  a.stale_days, a.apply and a.release_stale_tasks)}

    left = sum(len(r["prunable"]) + len(r["worktrees"]) + len(r["branches"])
               for r in result["repos"])
    stale = len(result["tasks"]["stale_handoffs"]) if result["tasks"] else 0
    if a.json:
        print(json.dumps(result, indent=2))
    else:
        verb = "removed" if a.apply else "would remove"
        for r in result["repos"]:
            for k, label in (("prunable", "dead worktree registration"),
                             ("worktrees", "landed worktree"), ("branches", "landed branch")):
                for item in r[k]:
                    print(f"{verb} {label}: {item}")
            if not a.quiet:
                for item in r["kept"]:
                    print(f"kept {item}")
            for e in r["errors"]:
                print(f"! {r['repo']}: {e}")
        t = result["tasks"]
        if t:
            for item in t["stale_handoffs"]:
                done = item[:8] in t["released"]
                print(("released" if done else "stale own hand-off (report only — "
                       "--apply --release-stale-tasks releases it)") + f": {item}")
            for e in t["errors"]:
                print(f"! tasks: {e}")
        if not a.quiet or left or stale:
            print(f"agent-janitor: {'applied' if a.apply else 'report'} — "
                  f"{left} git leftover(s), {stale} stale own hand-off(s)")
    return 1 if a.strict and (left if not a.apply else 0) + (
        stale - len(result["tasks"]["released"]) if result["tasks"] else 0) else 0


if __name__ == "__main__":
    sys.exit(main())
