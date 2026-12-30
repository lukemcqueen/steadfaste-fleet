"""One full run for changes that wait to land together (lib/full-run-queue.py through fleet-test.sh).

Each test drives the real fleet-test.sh and the real slot queue, in a slot directory of its own with ONE long slot.
pytest itself is replaced by a stub that queues, logs the commit it tests and writes a real receipt.

Known-bad cases, each a way this could lose a test run or a change:
  * a run that already held a slot was stopped, also when the slot came between the look and the stop;
  * a run stepped aside for a combined run that failed or was killed, and its commit was never tested;
  * a commit that merely contains or merely names another one counted as its combined commit;
  * a combined run that itself steps aside left the runs waiting on it to start again;
  * a conflict left a half-merged branch or a worktree; an interrupted run left a process, a ticket or a worktree.
"""
from __future__ import annotations

import importlib.util
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent
FLEET_TEST = REPO / "ops/scripts/fleet-test.sh"
LIB = REPO / "ops/scripts/lib"

STUB = '''#!{py}
import importlib.util, os, subprocess, sys, time
from pathlib import Path
def lib(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), Path({lib!r}) / (name + ".py"))
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); return mod
work = Path({work!r})
receipts = lib("test-receipt-check")
before = receipts.snapshot(".")
slot = lib("heavy-slot").HeavySlot("pytest:stub", "long")
slot.acquire(say=lambda t: None)
with open(work / "started", "a") as fh:
    fh.write(before["head"] + " " + str(os.getpid()) + "\\n")
while (work / "hold").exists():
    time.sleep(0.05)
rc = 1 if Path("broken").exists() else 0
receipts.write_receipt(".", before, receipts.snapshot("."), {{"kind": "full", "exit_status": rc}})
slot.release()
sys.exit(rc)
'''


def _load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_") + "_under_test", LIB / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Host:
    def __init__(self, tmp: Path):
        self.tmp, self.runs = tmp, []
        self.work = tmp / "work"
        self.work.mkdir()
        self.trees = tmp / "tmpdir"
        self.trees.mkdir()
        stub = tmp / "python-stub"
        stub.write_text(STUB.format(py=sys.executable, lib=str(LIB), work=str(self.work)))
        stub.chmod(0o755)
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("PYTEST_", "STEADFASTE_", "FLEET_TEST_", "GIT_"))}
        self.env.update({
            "STEADFASTE_STATE_DIR": str(tmp / "state"), "STEADFASTE_HEAVY_SLOT_DIR": str(tmp / "slots"),
            "STEADFASTE_LONG_SLOTS": "1", "FLEET_TEST_PYTHON": str(stub), "FLEET_FULL_RUN_POLL_S": "0.2",
            "TMPDIR": str(self.trees), "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"})
        self.repo = self.new_repo("repo")

    def git(self, *args, cwd=None):
        return subprocess.run(["git", "-C", str(cwd or self.repo), *args], check=True, capture_output=True, text=True,
                              env=self.env).stdout.strip()

    def new_repo(self, name):
        r = self.tmp / name
        r.mkdir()
        self.git("init", "-q", "-b", "main", cwd=r)
        (r / "shared").write_text("base\n")
        (r / "pytest.ini").write_text("[pytest]\n")
        self.git("add", "-A", cwd=r)
        self.git("commit", "-q", "-m", "base", cwd=r)
        return r

    def branch(self, name, files, repo=None, start="main"):
        """A worktree on a new branch with one commit."""
        d = self.tmp / f"wt-{name}"
        self.git("worktree", "add", "-q", "-b", name, str(d), start, cwd=repo)
        for rel, text in files.items():
            (d / rel).write_text(text)
        self.git("add", "-A", cwd=d)
        self.git("commit", "-q", "-m", f"change {name}", cwd=d)
        return d

    def head(self, d):
        return self.git("rev-parse", "HEAD", cwd=d)

    def start(self, d, *args):
        out = open(self.tmp / f"out-{len(self.runs)}", "w+")
        p = subprocess.Popen(["bash", str(FLEET_TEST), "--base", "main", *args], cwd=d, env=self.env, stdout=out,
                             stderr=subprocess.STDOUT, start_new_session=True)
        p.out = out
        self.runs.append(p)
        return p

    @staticmethod
    def text(p):
        return Path(p.out.name).read_text()

    def tickets(self):
        return list((self.tmp / "slots/queue").glob("*.ticket"))

    def started(self):
        f = self.work / "started"
        return [line.split()[0] for line in f.read_text().splitlines()] if f.exists() else []

    def until(self, what, why, timeout=30):
        end = time.monotonic() + timeout
        while not what():
            assert time.monotonic() < end, why + "\n" + "\n---\n".join(self.text(p) for p in self.runs)
            time.sleep(0.05)

    def block(self):
        """Hold the only long slot, as another job on the host does."""
        (self.work / "block").touch()
        code = ("import importlib.util,sys,time,pathlib\n"
                f"s=importlib.util.spec_from_file_location('h',{str(LIB / 'heavy-slot.py')!r})\n"
                "m=importlib.util.module_from_spec(s);s.loader.exec_module(m)\n"
                "h=m.HeavySlot('blocker','long');h.acquire(say=lambda t:None)\n"
                f"b=pathlib.Path({str(self.work / 'block')!r});r=pathlib.Path({str(self.work / 'blocking')!r});r.touch()\n"
                "while b.exists(): time.sleep(0.05)\nh.release()\n")
        p = subprocess.Popen([sys.executable, "-c", code], env=self.env, start_new_session=True)
        p.out = SimpleNamespace(name=os.devnull, close=lambda: None)
        self.runs.append(p)
        self.until((self.work / "blocking").exists, "the blocker got no slot")

    def unblock(self):
        (self.work / "block").unlink()

    def queued(self, d, *args):
        n = len(self.tickets())
        p = self.start(d, *args)
        self.until(lambda: len(self.tickets()) > n, "the run did not queue")
        return p

    def aside(self, p):
        self.until(lambda: "stepped aside" in self.text(p), "the waiting run did not step aside")

    def left_behind(self):
        records = list((self.tmp / "state/test-select/full-runs").glob("*"))
        return records + self.tickets() + list(self.trees.glob("fleet-test-*"))


@pytest.fixture
def host(tmp_path):
    h = Host(tmp_path)
    yield h
    for p in h.runs:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        p.wait()
        p.out.close()


def test_waiting_runs_step_aside_and_the_combined_commit_is_tested_once(host):
    a, b = host.branch("a", {"fa": "1"}), host.branch("b", {"fb": "1"})
    host.block()
    ra = host.queued(a, "--full")
    rb = host.queued(b, "--full")
    assert "change a" in host.text(rb) and f"--combine {host.head(a)[:12]}" in host.text(rb)
    assert "wait for a slot" not in host.text(ra)
    heads = host.head(a), host.head(b)
    rc = host.start(a, "--combine", "b")
    host.aside(ra)
    host.aside(rb)
    host.unblock()
    assert rc.wait(30) == 0, host.text(rc)
    assert (ra.wait(30), rb.wait(30)) == (8, 8)
    land = host.git("for-each-ref", "--format=%(refname:short)", "refs/heads/land")
    combined = host.git("rev-parse", land)
    assert host.started() == [combined] and land in host.text(ra) and "NOT tested on its own" in host.text(ra)
    assert {"fa", "fb"} <= set(host.git("ls-tree", "--name-only", land).split())
    assert (host.head(a), host.head(b)) == heads and host.left_behind() == []


@pytest.mark.parametrize("how", ["fails", "killed"])
def test_known_bad_a_combined_run_without_a_pass_leaves_the_waiting_run_to_test_itself(host, how):
    a, b = host.branch("a", {"fa": "1"}), host.branch("b", {"broken": "1"})
    host.block()
    ra = host.queued(a, "--full")
    rc = host.start(a, "--combine", "b")
    host.aside(ra)
    if how == "killed":
        os.killpg(rc.pid, signal.SIGKILL)
    host.unblock()
    assert ra.wait(30) == 0, host.text(ra)
    assert host.started()[-1] == host.head(a) and "now runs by itself" in host.text(ra)
    assert rc.wait(30) == (1 if how == "fails" else -signal.SIGKILL)


def test_known_bad_a_run_that_holds_a_slot_is_never_stopped(host):
    a = host.branch("a", {"fa": "1"})
    host.branch("b", {"fb": "1"})
    (host.work / "hold").touch()
    ra = host.start(a, "--full")
    host.until(host.started, "the run did not start")
    rc = host.queued(a, "--combine", "b")
    time.sleep(1)
    (host.work / "hold").unlink()
    assert ra.wait(30) == 0 and rc.wait(30) == 0
    assert host.started()[0] == host.head(a) and len(host.started()) == 2


def test_known_bad_a_slot_granted_between_the_look_and_the_stop_keeps_the_run(host):
    """The queue no longer lists the paused child: it owns a slot, so it must go on."""
    frq = _load("full-run-queue")
    run = frq.Run.__new__(frq.Run)
    run.child = subprocess.Popen(["sleep", "30"])
    try:
        run.slots = SimpleNamespace(status_data=lambda: {"lanes": {"long": {"queue": []}}})
        assert run._step_aside() is False
        assert run.child.poll() is None
        host.until(lambda: not subprocess.run(["ps", "-o", "state=", "-p", str(run.child.pid)], capture_output=True,
                                              text=True).stdout.startswith("T"), "the child stayed paused")
        run.slots = SimpleNamespace(status_data=lambda: {"lanes": {"long": {"queue": [{"pid": run.child.pid}]}}})
        assert run._step_aside() is True and run.child.poll() is not None
    finally:
        run.child.kill()
        run.child.wait()


def test_known_bad_containing_or_naming_a_commit_is_not_enough(host):
    frq = _load("full-run-queue")
    a = host.branch("a", {"fa": "1"})
    sha = host.head(a)
    child = host.branch("child", {"fc": "1"}, start="a")
    named = host.branch("named", {"fn": "1"})
    host.git("commit", "-q", "--amend", "-m", f"x\n\nCombined-Landing: {sha}", cwd=named)
    host.git("merge", "-q", "--no-ff", "-m", "y", "-m", f"Combined-Landing: {sha}", "named", cwd=a)
    recs = [{"commit": host.head(d), "plain": True} for d in (child, named, a)]
    assert frq.combined_runs(host.repo, sha, recs) == [recs[2]]
    assert frq.combined_runs(host.repo, sha, [{**recs[2], "plain": False}]) == [], "a narrowed run stands for nothing"


def test_combining_a_waiting_combined_run_keeps_it_one_run(host):
    a = host.branch("a", {"fa": "1"})
    host.branch("b", {"fb": "1"})
    d = host.branch("d", {"fd": "1"})
    host.block()
    ra = host.queued(a, "--full")
    c1 = host.start(a, "--combine", "b")
    host.aside(ra)
    land = host.git("for-each-ref", "--format=%(refname:short)", "refs/heads/land")
    c2 = host.start(d, "--combine", land)
    host.aside(c1)
    host.unblock()
    assert c2.wait(30) == 0, host.text(c2)
    assert (c1.wait(30), ra.wait(30)) == (8, 8), host.text(ra)
    assert len(host.started()) == 1 and host.left_behind() == []


def test_known_bad_a_conflict_keeps_nothing_and_runs_nothing(host):
    a = host.branch("a", {"shared": "a\n"})
    host.branch("b", {"shared": "b\n"})
    p = host.start(a, "--combine", "b")
    assert p.wait(30) == 7 and "conflicts in shared" in host.text(p) and "change b" in host.text(p)
    assert host.git("branch", "--list", "land/*") == "" and host.started() == [] and host.left_behind() == []
    assert host.git("worktree", "list").count("\n") == 2


def test_combine_refuses_a_dirty_tree_and_bad_arguments(host):
    a = host.branch("a", {"fa": "1"})
    host.branch("b", {"fb": "1"})
    assert host.start(a, "--combine").wait(30) == 2
    assert host.start(a, "--combine", "nope").wait(30) == 2
    assert host.start(a, "--combine", "main").wait(30) == 2, "already contained: nothing to combine"
    assert host.start(a, "--combine", "b", "--in-place").wait(30) == 2
    (a / "fa").write_text("uncommitted")
    assert host.start(a, "--combine", "b").wait(30) == 3
    assert host.started() == [] and host.git("branch", "--list", "land/*") == ""


def test_known_bad_another_repos_waiting_run_is_not_offered(host):
    a = host.branch("a", {"fa": "1"})
    other = host.branch("o", {"fo": "1"}, repo=host.new_repo("other"))
    host.block()
    host.queued(other, "--full")
    assert "wait for a slot" not in host.text(host.queued(a, "--full"))


def test_unreadable_records_cost_the_optimisation_not_the_run(host):
    a = host.branch("a", {"fa": "1"})
    (host.tmp / "state").mkdir()
    (host.tmp / "state/test-select").write_text("not a directory")
    p = host.start(a, "--full")
    assert p.wait(30) == 0 and "running as usual" in host.text(p) and host.started() == [host.head(a)]


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
@pytest.mark.parametrize("when", ["queued", "running", "waiting"])
def test_known_bad_an_interrupted_run_leaves_nothing(host, when, sig):
    a = host.branch("a", {"fa": "1"})
    host.branch("b", {"fb": "1"})
    if when == "running":
        (host.work / "hold").touch()
        p = host.start(a, "--full")
        host.until(host.started, "the run did not start")
    else:
        host.block()
        p = host.queued(a, "--full")
        if when == "waiting":
            c = host.start(a, "--combine", "b")
            host.aside(p)
    os.killpg(p.pid, sig)
    assert p.wait(30) not in (0, 8)
    if when == "waiting":
        os.killpg(c.pid, sig)
        c.wait(30)
    host.until(lambda: subprocess.run(["pgrep", "-g", str(p.pid)], capture_output=True).returncode == 1,
               "a process was left behind")
    # a dead waiter's ticket is removed by the next reader of the queue
    subprocess.run([sys.executable, str(LIB / "heavy-slot.py"), "status"], env=host.env, capture_output=True)
    assert host.left_behind() == []


def test_the_helper_is_deployed():
    assert '"ops/scripts/lib/full-run-queue.py"' in (REPO / "ops/scripts/fleet-update.sh").read_text()
