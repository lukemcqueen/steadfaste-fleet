#!/usr/bin/env python3
"""agent-janitor — agents clean up after themselves, mechanically.

WHY (2026-12-03 friction review): cleanup was a RULE agents had to remember —
"No dangling leftovers — DECIDE" appears in the close-out skills and was echoed
hundreds of times in 60 days of Hermes history — and every leftover cost a turn
of judgement. What actually accumulated was mechanical:

  * dead worktree registrations (a removed directory, e.g. a pytest tmp tree,
    stays listed as `prunable` in the main repo forever);
  * linked worktrees whose work already LANDED on origin/main, or is at least
    committed and PUSHED;
  * local branches that landed (fast-forward, merge, or squash);
  * this agent's OWN task slices handed out and never started (15 titus
    slices sat assigned-and-unstarted from 2026-10-20 — the live failure of
    tests/test_task_queue_evidence.py).

Every action is safe by construction — it removes only what is provably landed
or provably dead, never uncommitted work:

  worktree  removed only when: linked (never the main checkout), not locked, not
            the cwd, `git status --porcelain` EMPTY (no untracked files either),
            no process working in it, and its work is safe in git:
              LANDED (below) and untouched for 2h  -> branch deleted too
              else PUSHED (HEAD is on a remote) and untouched for 24h
                                                   -> branch KEPT
            Ignored files (build caches aside) are copied to
            ~/.steadfaste-fleet/backups/worktrees/ first. The tree is KEPT when
            they exceed 500 MB, or hold a secret (.env, key) that differs from
            the main checkout's copy: a secret is never copied somewhere new.
            Unfinished work (uncommitted, or neither merged nor pushed) is never
            removed. Untouched for a day, it is printed as STALLED on every run,
            --quiet included, because nothing else would ever raise it.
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
origin/main means nothing can be proven landed (pushed work still can be); no
task-db.py / no reachable store prints "task queue NOT checked" — never a
traceback. Runs on Linux and macOS (git + Python 3.10+, no GNU-only tools).

Usage:
  agent-janitor.py                 # report (default, read-only)
  agent-janitor.py --apply         # do the git cleanup (worktrees, branches, prune)
  agent-janitor.py --apply --release-stale-tasks   # also release own stale hand-offs
  agent-janitor.py --repo PATH ... # repos to sweep (default ~/steadfaste-fleet)
  agent-janitor.py --json          # machine-readable report

Exit: 0 always in report/apply mode (a janitor never blocks a deploy);
      --strict exits 1 when anything is left to clean (for doctor/CI use).
"""
from __future__ import annotations

import argparse
import filecmp
import importlib.util
import json
import os
import shutil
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


IDLE_SECONDS = 2 * 3600           # landed work
IDLE_PUSHED_SECONDS = 24 * 3600   # pushed, not merged: someone may come back to it
STALLED_SECONDS = 24 * 3600       # unfinished work nobody touched: named, never removed
ARCHIVE_ROOT = HOME / ".steadfaste-fleet" / "backups" / "worktrees"
ARCHIVE_LIMIT = 500 * 1024 * 1024
SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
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


def pushed(path: Path) -> bool:
    """True when HEAD is already on a remote, so removing the tree loses nothing."""
    r = git(path, "rev-list", "-n", "1", "HEAD", "--not", "--remotes")
    return r.returncode == 0 and not r.stdout.strip() and bool(_out(path, "remote"))


def _files(entry: Path) -> list[Path]:
    """Every file and symlink at or under `entry`, never following a link."""
    if entry.is_symlink() or not entry.is_dir():
        return [entry]
    found = []
    for root, dirs, names in os.walk(entry):
        dirs[:] = [d for d in dirs if d not in CACHE_NAMES]
        found += [Path(root) / n for n in names]
        found += [Path(root) / d for d in dirs if (Path(root) / d).is_symlink()]
    return found


def _is_secret(path: Path) -> bool:
    name = path.name
    return (name == ".env" or name.startswith(".env.") or name.endswith(".env")
            or name.startswith("id_") or name.endswith(SECRET_SUFFIXES))


def to_archive(repo: Path, tree: Path) -> tuple[list[Path], str]:
    """(files removal would lose, reason to keep the tree instead)."""
    wanted, size = [], 0
    for entry in precious_ignored(tree):
        for item in _files(tree / entry.rstrip("/")):
            twin = repo / item.relative_to(tree)
            try:
                if (not item.is_symlink() and twin.is_file()
                        and filecmp.cmp(item, twin, shallow=False)):
                    continue  # a copy of the main checkout's file
                size += item.lstat().st_size
            except OSError as exc:
                return [], f"cannot read ignored file {item.name}: {exc}"
            if _is_secret(item):
                return [], f"holds a secret found only here: {item.relative_to(tree)}"
            wanted.append(item)
            if size > ARCHIVE_LIMIT:
                return [], f"ignored files too large to archive (over {ARCHIVE_LIMIT} bytes)"
    return wanted, ""


def archive(repo: Path, tree: Path, files: list[Path]) -> Path:
    """Copy `files` to a private folder; raises OSError if any copy is incomplete."""
    dest = ARCHIVE_ROOT / repo.name / f"{tree.name}-{time.strftime('%Y%m%d-%H%M%S')}"
    dest.mkdir(parents=True, exist_ok=True)
    ARCHIVE_ROOT.chmod(0o700)
    for item in files:
        target = dest / item.relative_to(tree)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(item, target, follow_symlinks=False)
        if target.lstat().st_size != item.lstat().st_size:
            raise OSError(f"short copy of {item}")
    return dest


def recently_used(path: Path, idle: int, extra: list[Path] = []) -> bool:
    """Created, committed to, staged in, or an ignored file written within `idle` s."""
    gitdir = _out(path, "rev-parse", "--absolute-git-dir")
    if not gitdir:
        return True  # cannot tell → keep
    marks = [path / ".git", *(Path(gitdir) / n for n in ("HEAD", "index", "logs/HEAD")),
             *extra]
    newest = max((m.lstat().st_mtime for m in marks if m.exists()), default=time.time())
    return time.time() - newest < idle


def stalled_days(path: Path) -> int:
    """Whole days since the last commit, checkout or edit; 0 when recent or unknown.

    The index is not a mark here: any plain `git status` rewrites it, so one look
    at a forgotten tree would make it seem active again."""
    gitdir = _out(path, "rev-parse", "--absolute-git-dir")
    if not gitdir:
        return 0
    changed = git(path, "--no-optional-locks", "status", "--porcelain", "-z",
                  "--no-renames", "--untracked-files=all").stdout.split("\0")
    marks = [path / ".git", Path(gitdir) / "HEAD", Path(gitdir) / "logs" / "HEAD",
             *(path / item[3:] for item in changed if item)]
    newest = max((m.lstat().st_mtime for m in marks if m.exists()), default=time.time())
    return int(max(0, time.time() - newest) // STALLED_SECONDS)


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


# Never walked: system and media folders (macOS asks permission to read some).
SKIP_DIRS = {"Library", "Applications", "Movies", "Music", "Pictures", "Downloads",
             "node_modules", "venv", "vendor", "dist", "build", "target"}
SEARCH_DEPTH = 4


def find_checkouts(home: Path) -> list[Path]:
    """Main git checkouts under `home`, nested ones included (~/Developer/x/repo)."""
    found, queue = [], [(home, 0)]
    while queue:
        folder, depth = queue.pop()
        try:  # an unsearchable entry (root-owned, macOS TCC) must not end the run
            children = list(folder.iterdir())
        except OSError:
            continue
        for d in children:
            try:
                if d.name.startswith(".") or d.name in SKIP_DIRS or d.is_symlink() \
                        or not d.is_dir():
                    continue
                if (d / ".git").is_dir():
                    found.append(d)
                elif depth + 1 < SEARCH_DEPTH and not (d / ".git").exists():
                    queue.append((d, depth + 1))
            except OSError:
                continue
    return sorted(found)


def sweep_repo(repo: Path, apply: bool, branches: bool = True,
               idle: int | None = None) -> dict:
    idle = IDLE_SECONDS if idle is None else idle
    report = {"repo": str(repo), "prunable": [], "worktrees": [], "branches": [],
              "archived": [], "kept": [], "stalled": [], "errors": []}
    if not (repo / ".git").exists():
        report["errors"].append("not a git checkout")
        return report
    fetched = git(repo, "fetch", "-q", "origin", "main")
    if fetched.returncode != 0:
        report["errors"].append("fetch origin main failed — using the local origin/main")
    has_main = bool(_out(repo, "rev-parse", "--verify", "-q", MAIN_REF))
    if not has_main:
        report["errors"].append(f"no {MAIN_REF} — nothing can be proven landed")

    # 1. dead registrations
    dry = git(repo, "worktree", "prune", "--dry-run", "-v")
    report["prunable"] = [ln for ln in (dry.stdout + dry.stderr).splitlines() if ln.strip()]
    if apply and report["prunable"]:
        git(repo, "worktree", "prune")

    # 2. finished linked worktrees (landed, or pushed)
    cwd = Path.cwd().resolve()
    wts = worktrees(repo)
    checked_out = set()
    cwds = process_cwds()
    for i, wt in enumerate(wts):
        path = Path(wt.get("worktree", ""))
        branch = str(wt.get("branch", "")).removeprefix("refs/heads/")
        if branch:
            checked_out.add(branch)
        if i == 0 or wt.get("prunable"):
            continue  # main checkout, or dead dir (handled above)
        why, files, merged, unfinished = None, [], False, False
        if wt.get("locked"):
            why = "locked"
        elif cwd == path.resolve() or path.resolve() in cwd.parents:
            why = "current directory"
        # --no-optional-locks: a probe must not rewrite the index (that resets
        # the idle clock) or take index.lock under a working agent.
        elif (_out(path, "--no-optional-locks", "status", "--porcelain")
              or git(path, "--no-optional-locks", "status").returncode != 0):
            why, unfinished = "has uncommitted or untracked changes", True
        else:
            merged = bool(branch) and has_main and landed(repo, branch)
            if not merged and not pushed(path):
                why, unfinished = "has commits that are neither merged nor pushed", True
        if not why:
            files, why = to_archive(repo, path)
        if not why:
            wait = idle if merged else IDLE_PUSHED_SECONDS
            if recently_used(path, wait, files):
                why = f"used within the last {wait // 3600}h"
            elif cwds is None:
                why = "cannot tell whether a process is using it"
            elif any(c == path.resolve() or path.resolve() in c.parents for c in cwds):
                why = "a process is working in it"
        label = f"{path} [{branch or 'detached'}]"
        if why:
            report["kept"].append(f"{label}: {why}")
            days = stalled_days(path) if unfinished else 0
            if days:
                report["stalled"].append(f"{label}: {why}; untouched for {days} day(s)")
            continue
        report["worktrees"].append(label)
        if apply:
            if files:
                try:
                    report["archived"].append(f"{path} -> {archive(repo, path, files)}")
                except OSError as exc:
                    report["errors"].append(f"archive {path}: {exc} — worktree kept")
                    report["worktrees"].remove(label)
                    continue
            r = git(repo, "worktree", "remove", str(path))
            if r.returncode != 0:
                report["errors"].append(f"worktree remove {path}: {r.stderr.strip()[:200]}")
                continue
            checked_out.discard(branch)
            if merged:
                git(repo, "branch", "-D", branch)
                report["branches"].append(f"{branch} (with its worktree)")
            elif branch:
                checked_out.add(branch)  # kept: not merged yet

    # 3. landed local branches not checked out anywhere
    if not branches or not has_main:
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
                 HOME / ".steadfaste-fleet" / "scripts" / "task-db.py",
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
    ap.add_argument("--no-tasks", action="store_true", help="skip the task-queue sweep")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--quiet", action="store_true", help="print only actions, stalled worktrees and errors")
    ap.add_argument("--strict", action="store_true", help="exit 1 when anything is left")
    a = ap.parse_args(argv)

    repos = [Path(os.path.expanduser(str(r))) for r in (a.repo or DEFAULT_REPOS)]
    swept = [sweep_repo(r, a.apply) for r in repos if r.exists()]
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
                             ("worktrees", "finished worktree"), ("branches", "landed branch")):
                for item in r[k]:
                    print(f"{verb} {label}: {item}")
            for item in r["archived"]:
                print(f"archived ignored files: {item}")
            for item in r["stalled"]:  # even with --quiet: nothing else ever raises it
                print(f"STALLED worktree, finish it or ask the operator: {item}")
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
