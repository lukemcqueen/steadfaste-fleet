#!/usr/bin/env python3
"""One full test run for changes that wait to land together (operator 2026-12-30). Called by fleet-test.sh.

  full-run-queue.py combine --repo R --worktree DIR REF...    merge HEAD and every REF on a new land/<time> branch
  full-run-queue.py gather --repo R --worktree DIR            the same with the work already merged into main (default)
  full-run-queue.py run --repo R --dir DIR [--branch B] [--narrowed] -- CMD...     run a full test run

run (automatic): the run is listed in <state>/test-select/full-runs/<pid>.json, flocked for as long as it lives. It
  * names the other full runs of this repo that still wait for a host slot, with the command that combines them;
  * STEPS ASIDE while it is itself still queued, when a live full run tests a combined commit made of this one: it
    stops its queued child and waits. Combined run passed: exit 8, land that commit. Anything else (it failed, was
    stopped, left no receipt): this run queues again and runs by itself.
Exit 8 is not a pass: no receipt is written for the commit that stepped aside, so every gate still refuses it.

combine (explicit): ordinary `git merge --no-ff` with the repo's hooks, in a worktree of its own. Each merge carries
one `Combined-Landing: <sha>` line per input, and the inputs of an input (so a run that waits on one combined commit
finds the next one). A conflict leaves no branch and no worktree: exit 7. Never pushes, never moves a branch.

gather (automatic, every repo; operator 2026-12-30): the latest session that needs a full run tests all merged work
with it. Merged means: on the repo's default branch, here or on origin. A branch that is not merged there is left
alone. Work that conflicts is left out and named; when nothing is to be added, or anything goes wrong, it prints
nothing and the caller tests its own commit. The same inputs give the same land/ branch again. Waiting full runs of
commits that are contained in the result are named in it too, so they step aside.

Stepping aside cannot stop a run that has started: the child is paused (SIGSTOP) before the queue is read, and its
ticket is removed only when it owns a slot, so a paused child with a ticket has run no test and cannot start one.

Limits: plain pytest, --in-place and CI-box runs are not seen. A queue or record that cannot be read costs the
optimisation, never the run.
"""
from __future__ import annotations

import argparse
import fcntl
import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFLICT, STEPPED_ASIDE = 7, 8          # outside pytest's own 0-5 and fleet-test's 2 and 3
NAMES = re.compile(r"^Combined-Landing: ([0-9a-f]{40,64})$", re.M)
POLL = float(os.environ.get("FLEET_FULL_RUN_POLL_S", "3"))


def say(text: str) -> None:
    print(f"fleet-test: {text}", flush=True)


def git(repo, *args, check=True):
    out = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if check and out.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:3])}: {(out.stderr or out.stdout).strip()}")
    return out.stdout.strip() if check else out


def _lib(name: str):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def is_ancestor(repo, old, new) -> bool:
    return git(repo, "merge-base", "--is-ancestor", old, new, check=False).returncode == 0


# ── combine ──────────────────────────────────────────────────────────────────────────────────────────────────────────

def default_refs(repo: str) -> list:
    """The repo's default branch, on origin (fetched when it answers) and here."""
    out = git(repo, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD", check=False).stdout.strip()
    names = [out.split("/", 1)[1]] if "/" in out else ["main", "master"]

    def exists(ref):
        return git(repo, "rev-parse", "--verify", "--quiet", ref, check=False).returncode == 0

    for name in names:
        if exists(f"refs/remotes/origin/{name}") or exists(f"refs/heads/{name}"):
            break
    else:
        return []
    if exists(f"refs/remotes/origin/{name}"):
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes -o ConnectTimeout=10")
        try:
            ok = subprocess.run(["git", "-C", str(repo), "fetch", "-q", "origin", name], env=env, timeout=60,
                                stdin=subprocess.DEVNULL, capture_output=True).returncode == 0
        except subprocess.TimeoutExpired:
            ok = False
        if not ok:
            print(f"fleet-test: origin did not answer; using the last known origin/{name}", file=sys.stderr)
    return [r for r in (f"refs/remotes/origin/{name}", f"refs/heads/{name}") if exists(r)]


def waiting_commits(repo: str) -> list:
    """Commits of this repo's live full runs. Unknown is none: it costs one extra run, never a test."""
    try:
        records = Records.__new__(Records)
        records.dir, records.path = _lib("test-receipt-check").state_dir() / "test-select" / "full-runs", None
        common = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
        records.mine = {"common": os.path.realpath(common)}
        return [r["commit"] for r in records.others() if r.get("plain")]
    except Exception:
        return []


def same_landing(repo: str, names: list) -> str:
    """The land/ branch an earlier call made from exactly these inputs, or ''."""
    for branch in git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/land").splitlines():
        body = git(repo, "log", "-1", "--format=%B", branch)
        if set(NAMES.findall(body)) == set(names) and all(is_ancestor(repo, n, branch) for n in names):
            return branch
    return ""


def gather(repo: str, worktree: str) -> int:
    refs = default_refs(repo)
    head = git(repo, "rev-parse", "HEAD")
    if all(is_ancestor(repo, r, head) for r in refs):
        return 0
    return combine(repo, worktree, refs, auto=True)


def combine(repo: str, worktree: str, refs: list, auto: bool = False) -> int:
    if not auto and git(repo, "status", "--porcelain"):
        print("fleet-test: --combine needs a clean working tree: commit first", file=sys.stderr)
        return 3
    head = git(repo, "rev-parse", "HEAD")
    inputs = [head]
    for ref in refs:
        found = git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
        if found.returncode != 0:
            print(f"fleet-test: --combine: no such commit: {ref}", file=sys.stderr)
            return 2
        sha = found.stdout.strip()
        if is_ancestor(repo, sha, head):
            if not auto:
                print(f"fleet-test: {ref} is already contained in HEAD", file=sys.stderr)
        elif sha not in inputs:
            inputs.append(sha)
    if len(inputs) == 1:
        print("fleet-test: nothing to combine: use --full", file=sys.stderr)
        return 2
    base = git(repo, "merge-base", "--octopus", *inputs, check=False).stdout.strip()
    names = list(inputs)
    for sha in inputs:
        body = git(repo, "log", "--format=%B", sha, *(["--not", base] if base else []))
        names += [n for n in NAMES.findall(body) if n not in names]
    if auto:
        names += [c for c in dict.fromkeys(waiting_commits(repo)) if c not in names
                  and any(is_ancestor(repo, c, sha) for sha in inputs)]
        again = same_landing(repo, names)
        if again:
            git(repo, "worktree", "add", "-q", "--detach", worktree, again)
            print(again)
            return 0
    trailer = "\n".join(f"Combined-Landing: {n}" for n in names)

    stem = branch = time.strftime("land/%Y%m%d-%H%M%S")
    n = 1
    while git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", check=False).returncode == 0:
        n += 1
        branch = f"{stem}-{n}"
    git(repo, "worktree", "add", "-q", "-b", branch, worktree, head)
    done = False
    try:
        for sha in inputs[1:]:
            if is_ancestor(worktree, sha, "HEAD"):
                continue
            subject = git(repo, "log", "-1", "--format=%h %s", sha)
            out = git(worktree, "merge", "--no-ff", "-m", f"Merge {subject}", "-m", trailer, sha, check=False)
            if out.returncode != 0:
                files = git(worktree, "diff", "--name-only", "--diff-filter=U").splitlines()
                why = f"conflicts in {', '.join(files)}" if files else (out.stderr or out.stdout).strip()
                if auto:
                    # The landing must not claim what it does not contain: start over without this input.
                    print(f"fleet-test: left out {subject}: {why}\n  It is merged into the main branch, so your "
                          f"commit needs this merge before it can land.", file=sys.stderr)
                    git(repo, "worktree", "remove", "--force", worktree, check=False)
                    git(repo, "branch", "-D", branch, check=False)
                    done = True
                    rest = [s for s in inputs[1:] if s != sha]
                    return combine(repo, worktree, rest, auto=True) if rest else 0
                print(f"fleet-test: cannot combine {subject}: {why}\n"
                      f"  Nothing was kept. Leave it out, or merge it by hand.", file=sys.stderr)
                return CONFLICT
        done = True
    finally:
        if not done:
            git(repo, "worktree", "remove", "--force", worktree, check=False)
            git(repo, "branch", "-D", branch, check=False)       # created above by this call
    print(branch)
    return 0


# ── run ──────────────────────────────────────────────────────────────────────────────────────────────────────────────

class Records:
    """The live full runs of this host. A record counts only while its writer holds the flock on it."""

    def __init__(self, state: Path, mine: dict):
        self.dir = state / "test-select" / "full-runs"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / f"{os.getpid()}.json"
        tmp = self.dir / f".{os.getpid()}.tmp"
        self.fd = os.open(tmp, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o644)
        fcntl.flock(self.fd, fcntl.LOCK_EX)         # locked before it is visible
        os.rename(tmp, self.path)
        self.mine = mine
        self.update()

    def update(self, **more) -> None:
        self.mine.update(more)
        data = json.dumps(self.mine).encode()
        os.pwrite(self.fd, data, 0)
        os.ftruncate(self.fd, len(data))

    def others(self) -> list:
        out = []
        for path in self.dir.glob("*.json"):
            if path == self.path:
                continue
            try:
                fd = os.open(path, os.O_RDWR)
            except OSError:
                continue
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    os.unlink(path)                 # its writer is gone
                    continue
                except OSError:
                    pass
                rec = json.loads(os.pread(fd, 65536, 0))
            except (OSError, ValueError):
                continue
            finally:
                os.close(fd)
            if rec.get("common") == self.mine["common"]:
                out.append(rec)
        return out

    def close(self) -> None:
        try:
            os.unlink(self.path)
        except OSError:
            pass
        os.close(self.fd)


def queued_pids(slots) -> set:
    return {t["pid"] for lane in slots.status_data()["lanes"].values() for t in lane["queue"]}


def combined_runs(repo, commit: str, others: list) -> list:
    """Live full runs of a commit that was made by --combine out of `commit`, directly or through another one."""
    return [r for r in others if r.get("plain") and r["commit"] != commit
            and commit in NAMES.findall(git(repo, "log", "-1", "--format=%B", r["commit"]))
            and is_ancestor(repo, commit, r["commit"])]


def passed(receipts, repo, commit: str) -> bool:
    tree = git(repo, "rev-parse", f"{commit}^{{tree}}")
    for path in receipts.receipts_dir(receipts.repo_slug(repo)).glob("*.json"):
        try:
            r = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if (r.get("tree") == tree and r.get("kind") == "full" and r.get("valid") is True
                and r.get("exit_status") == 0 and not r.get("dirty")):
            return True
    return False


class Run:
    def __init__(self, repo, workdir, branch, narrowed, cmd):
        self.repo, self.dir, self.cmd, self.plain = repo, workdir, cmd, not narrowed
        self.child = self.records = self.stop = None
        self.stop_at = 0.0
        self.commit = git(workdir, "rev-parse", "HEAD")
        try:
            self.slots, self.receipts = _lib("heavy-slot"), _lib("test-receipt-check")
            common = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
            self.records = Records(self.receipts.state_dir(), {
                "pid": os.getpid(), "child": None, "commit": self.commit, "common": os.path.realpath(common),
                "branch": branch, "plain": self.plain})
        except Exception as exc:
            self._off(exc)

    def _off(self, exc) -> None:
        say(f"cannot look for runs to combine with ({exc}); running as usual")
        if self.records:
            self.records.close()
        self.records = None

    def _on_signal(self, sig, _frame) -> None:
        self.stop, self.stop_at = sig, time.monotonic()
        if sig != signal.SIGINT and self.child and self.child.poll() is None:
            self.child.send_signal(sig)
        # Ctrl-C reaches the child from the terminal too; a second SIGINT would cut its teardown short (see _reap)

    def _start(self) -> None:
        self.child = subprocess.Popen(self.cmd, cwd=self.dir)
        if self.records:
            self.records.update(child=self.child.pid)
        if self.stop:                                # the signal came while the child was being started
            self.child.send_signal(self.stop)

    def _reap(self, timeout: float):
        try:
            rc = self.child.wait(timeout)
            return 128 - rc if rc < 0 else rc
        except subprocess.TimeoutExpired:
            if self.stop == signal.SIGINT and time.monotonic() - self.stop_at > 5:
                self.stop_at = time.monotonic()
                self.child.send_signal(signal.SIGINT)      # only this process was signalled
            return None

    def _notice(self) -> None:
        queued = queued_pids(self.slots)
        waiting = [r for r in self.records.others() if r.get("child") in queued and r["commit"] != self.commit
                   and not is_ancestor(self.repo, r["commit"], self.commit)
                   and not is_ancestor(self.repo, self.commit, r["commit"])]
        if waiting:
            say(f"{len(waiting)} other full run(s) of this repo wait for a slot:")
            for r in waiting:
                print("  " + git(self.repo, "log", "-1", "--format=%h %s", r["commit"]), flush=True)
            say("if these are to land together, test them ONCE (the waiting runs step aside by themselves): "
                "fleet-test.sh --combine " + " ".join(r["commit"][:12] for r in waiting))

    def _step_aside(self) -> bool:
        """Stop the child if it is still queued. True when it was stopped."""
        self.child.send_signal(signal.SIGSTOP)
        queued = False
        try:
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:       # the pause must have taken effect before the queue is read
                state = subprocess.run(["ps", "-o", "state=", "-p", str(self.child.pid)], capture_output=True,
                                       text=True).stdout.strip()
                if state.startswith("T"):
                    queued = self.child.pid in queued_pids(self.slots)
                    break
                time.sleep(0.02)
        finally:
            if queued:
                self.child.terminate()
            self.child.send_signal(signal.SIGCONT)
        if queued:
            self.child.wait()
        return queued

    def _wait_for(self, runs: list) -> int | None:
        """Wait while a combined run lives. STEPPED_ASIDE when one passed, None when this run must run itself."""
        self.child = None
        self.records.update(child=None)
        first = runs[0]
        say(f"stepped aside: {first['commit'][:12]} ({first.get('branch') or 'no branch'}) contains this commit and "
            f"is being tested. Waiting for its result; if it does not pass, this run queues again by itself.")
        seen = {}
        while runs:
            seen.update({r["commit"]: r for r in runs})
            for _ in range(max(1, int(POLL / 0.2))):
                if self.stop:
                    return 128 + self.stop
                time.sleep(min(POLL, 0.2))
            runs = combined_runs(self.repo, self.commit, self.records.others())
        for commit, r in reversed(list(seen.items())):
            if passed(self.receipts, self.repo, commit):
                say(f"NOT tested on its own: {self.commit[:12]} passed as part of {commit} "
                    f"({r.get('branch') or 'no branch'}). Land that commit instead (exit {STEPPED_ASIDE}).")
                return STEPPED_ASIDE
        say("the combined run did not pass or left no receipt; this commit now runs by itself")
        return None

    def main(self) -> int:
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            if signal.getsignal(sig) != signal.SIG_IGN:      # nohup, or a background job: stays ignored
                signal.signal(sig, self._on_signal)
        try:
            if self.records:
                try:
                    self._notice()
                except Exception as exc:
                    self._off(exc)
            self._start()
            while True:
                rc = self._reap(POLL)
                if rc is not None:
                    return rc
                if not self.records or not self.plain or self.stop:
                    continue
                try:
                    if self.child.pid not in queued_pids(self.slots):
                        continue
                    runs = combined_runs(self.repo, self.commit, self.records.others())
                    aside = bool(runs) and self._step_aside()
                except Exception as exc:
                    self._off(exc)
                    continue
                if aside:
                    try:
                        rc = self._wait_for(runs)
                    except Exception as exc:
                        self._off(exc)
                        rc = None
                    if rc is not None:
                        return rc
                    self._start()
        finally:
            if self.records:
                self.records.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="what", required=True)
    c = sub.add_parser("combine")
    c.add_argument("--repo", required=True)
    c.add_argument("--worktree", required=True)
    c.add_argument("refs", nargs="+")
    g = sub.add_parser("gather")
    g.add_argument("--repo", required=True)
    g.add_argument("--worktree", required=True)
    r = sub.add_parser("run")
    r.add_argument("--repo", required=True)
    r.add_argument("--dir", required=True)
    r.add_argument("--branch", default="")
    r.add_argument("--narrowed", action="store_true", help="extra pytest arguments: never a stand-in for a full run")
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = []
    if "--" in argv:
        cut = argv.index("--")
        argv, cmd = argv[:cut], argv[cut + 1:]
    a = ap.parse_args(argv)
    if a.what == "gather":
        try:
            return gather(a.repo, a.worktree)
        except (RuntimeError, OSError) as exc:
            print(f"fleet-test: could not add the merged work ({exc}); testing this commit alone", file=sys.stderr)
            return 1
    if a.what == "combine":
        try:
            return combine(a.repo, a.worktree, a.refs)
        except RuntimeError as exc:
            print(f"fleet-test: --combine: {exc}", file=sys.stderr)
            return 2
    if not cmd:
        ap.error("run needs a command after --")
    return Run(a.repo, a.dir, a.branch, a.narrowed, cmd).main()


if __name__ == "__main__":
    sys.exit(main())
