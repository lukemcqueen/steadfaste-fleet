"""Host-wide heavy-job lanes (operator 2026-12-18: do not saturate the shared dev host; 2026-12-24: a queued job always
runs, jobs run in parallel, one job never holds up all the others, and the operator can move a job to the front).

Every test uses its own slot directory (STEADFASTE_HEAVY_SLOT_DIR), one slot per lane unless it says otherwise, and a
clean marker, so none of them touches the live host lanes or inherits the slot the surrounding pytest run holds.

Known-bad cases, each of which the old guard got wrong or a careless change would break: a waiter behind a full lane
gave up with exit 75 (now it runs); a job in one lane delayed another lane; a hung holder kept its slot for ever; a
forged marker skipped the limit; a dead waiter kept its place; time spent queued counted against the run limit.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
LIB = REPO / "ops/scripts/lib/heavy-slot.py"
PLUGIN = REPO / "tests/plugins/fleet_pytest_progress.py"
PY = sys.executable
CLEAN = ("STEADFASTE_HEAVY_SLOT_HELD", "STEADFASTE_PROGRESS_ACTIVE", "STEADFASTE_HEAVY_SLOT_OFF",
         "STEADFASTE_HEAVY_PRIORITY", "STEADFASTE_QUICK_CAP", "STEADFASTE_LONG_CAP", "STEADFASTE_DEPLOY_CAP")
ONE_EACH = {"STEADFASTE_QUICK_SLOTS": "1", "STEADFASTE_LONG_SLOTS": "1", "STEADFASTE_DEPLOY_SLOTS": "1",
            "STEADFASTE_HEAVY_KILL_GRACE": "1", "STEADFASTE_HEAVY_TICK": "0.1"}


def _load(path=LIB, name="heavy_slot_under_test"):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def hs(tmp_path, monkeypatch):
    monkeypatch.setenv("STEADFASTE_HEAVY_SLOT_DIR", str(tmp_path / "slots"))
    for k, v in ONE_EACH.items():
        monkeypatch.setenv(k, v)
    for k in CLEAN:
        monkeypatch.delenv(k, raising=False)
    return _load()


def _env(tmp_path, **extra):
    env = {k: v for k, v in os.environ.items() if k not in CLEAN}
    env.update(STEADFASTE_HEAVY_SLOT_DIR=str(tmp_path / "slots"), **ONE_EACH)
    env.update(extra)
    return env


def _run(tmp_path, *args, env=None, timeout=60):
    return subprocess.run([PY, str(LIB), *args], env=_env(tmp_path, **(env or {})),
                          capture_output=True, text=True, timeout=timeout)


def _start(tmp_path, *args, env=None):
    return subprocess.Popen([PY, str(LIB), *args], env=_env(tmp_path, **(env or {})),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _status(tmp_path, env=None):
    return json.loads(_run(tmp_path, "status", "--json", env=env).stdout)["lanes"]


def _until(cond, what, seconds=20):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        got = cond()
        if got:
            return got
        time.sleep(0.02)
    raise AssertionError(f"never happened: {what}")


def _until_let_go(tmp_path):
    """Shell: run until the test calls _let_go (at most 60 s). A job that ends on a signal, not after N seconds,
    neither wastes the rest of N nor ends too early on a busy host."""
    return f"i=0; while [ ! -e {tmp_path / 'let-go'} ] && [ $i -lt 1200 ]; do sleep 0.05; i=$((i+1)); done"


def _let_go(tmp_path):
    (tmp_path / "let-go").touch()


def _holder(tmp_path, seconds=30, lane="long", label="holder", env=None, extra=()):
    """Holds a slot for `seconds`, or until _let_go when seconds is None."""
    cmd = ["sh", "-c", _until_let_go(tmp_path)] if seconds is None else ["sleep", str(seconds)]
    p = _start(tmp_path, "run", "--lane", lane, "--label", label, *extra, "--", *cmd, env=env)
    _until(lambda: any(h["label"] == label for h in _status(tmp_path, env)[lane]["holders"]), f"{label} holds a slot")
    return p


def _queued(tmp_path, label, lane="long", env=None):
    _until(lambda: any(t["label"] == label for t in _status(tmp_path, env)[lane]["queue"]), f"{label} is queued")


def _stop(*procs):
    for p in procs:
        if p.poll() is None:
            p.terminate()
    for p in procs:
        try:
            p.wait(timeout=15)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
        for stream in (p.stdout, p.stderr):
            if stream:
                stream.close()


def _ledger(tmp_path):
    path = tmp_path / "slots" / "ledger.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _t(name, cap=100.0, raised=False, excl=None):
    return {"name": name, "pid": 1, "label": name, "cap": cap, "raised": raised, "excl": excl, "prio": None,
            "prio_ns": 0}


# ── the queue rule (pure) ────────────────────────────────────────────────────────────────────────────────────────────

def test_a_raised_cap_job_at_the_head_does_not_block_a_normal_job(hs):
    """Known-bad case: strict first-in-first-out would leave slot 1 idle while the head waits for slot 0."""
    queue = [_t("big", raised=True), _t("normal")]
    assert hs.assign("long", [1], queue, set()) == {"normal": 1}
    assert hs.assign("long", [0, 1], queue, set()) == {"big": 0, "normal": 1}


def test_a_raised_cap_job_gets_slot_0_before_a_younger_normal_job(hs):
    """Known-bad case: without this the raised-cap job could be passed for ever."""
    assert hs.assign("long", [0], [_t("big", raised=True), _t("normal")], set()) == {"big": 0}
    assert hs.assign("quick", [0], [_t("big", raised=True), _t("normal")], set()) == {"normal": 0}   # long lane only


def test_a_head_blocked_by_its_exclusive_name_does_not_block_the_next_job(hs):
    queue = [_t("deploy-a", excl="db"), _t("other")]
    assert hs.assign("long", [0], queue, {"db"}) == {"other": 0}
    assert hs.assign("long", [0], queue, set()) == {"deploy-a": 0}
    both = [_t("a", excl="db"), _t("b", excl="db"), _t("c")]
    assert hs.assign("long", [0, 1], both, set()) == {"a": 0, "c": 1}        # never two with one name in one pass


def test_the_latest_start_time_is_a_real_bound(hs):
    """Each job ahead is counted for its whole cap plus the kill grace: the printed time cannot be beaten by more."""
    assert hs.latest_start("long", "me", [_t("me")]) == 0                     # empty lane: now
    s = hs.HeavySlot("holder", "long", cap=100, enforce=False)
    assert s.acquire()
    try:
        eta = hs.latest_start("long", "me", [_t("ahead", cap=50), _t("me")])
        assert 150 <= eta <= 153, eta                                         # (100 + 1) + (50 + 1)
    finally:
        s.release()


def test_bad_caps_and_names_are_refused(hs, tmp_path):
    with pytest.raises(ValueError):
        hs.HeavySlot("x", "long", cap=hs.MAX_CAP + 1)
    with pytest.raises(ValueError):
        hs.HeavySlot("x", "quick", cap=400)                                   # only the long lane takes more
    with pytest.raises(ValueError):
        hs.HeavySlot("x", "nope")
    with pytest.raises(ValueError):
        hs.HeavySlot("x", "long", exclusive="../etc")
    assert _run(tmp_path, "run", "--cap", "99999", "--", "true").returncode == 2


def test_full_suites_share_the_worker_budget(hs, monkeypatch):
    monkeypatch.setattr(hs.os, "cpu_count", lambda: 10)
    monkeypatch.setattr(hs, "holders", lambda lane: [])
    assert hs.parallel_test_workers() == 8
    monkeypatch.setattr(hs, "holders", lambda lane: [{"slot": "long-0"}])
    assert hs.parallel_test_workers() == 2
    monkeypatch.setattr(hs.os, "cpu_count", lambda: 32)
    assert hs.parallel_test_workers() == 8
    monkeypatch.setattr(hs, "holders", lambda lane: [{"slot": f"long-{i}"} for i in range(3)])
    assert hs.parallel_test_workers() == 8
    monkeypatch.setattr(hs.os, "cpu_count", lambda: 28)
    assert hs.parallel_test_workers() == 4
    monkeypatch.setattr(hs.os, "cpu_count", lambda: 2)
    assert hs.parallel_test_workers() == 1


def test_default_lanes_run_jobs_in_parallel(hs, monkeypatch):
    for lane in ("QUICK", "LONG", "DEPLOY"):
        monkeypatch.delenv(f"STEADFASTE_{lane}_SLOTS")
    assert hs.capacity("quick") >= 1 and hs.capacity("long") >= 1 and hs.capacity("deploy") == 1
    assert hs.capacity("quick") + hs.capacity("long") >= 2                    # never one job at a time
    if (os.cpu_count() or 0) == 10:
        assert (hs.capacity("quick"), hs.capacity("long")) == (3, 2)


# ── a queued job always runs ─────────────────────────────────────────────────────────────────────────────────────────

def test_a_waiter_behind_a_full_lane_runs_when_the_slot_frees(tmp_path):
    """Known-bad case (the operator's complaint): the old guard waited, then exited 75 and the job never ran."""
    h = _holder(tmp_path, seconds=3)
    try:
        r = _run(tmp_path, "run", "--label", "second", "--", "true")
        assert r.returncode == 0, r
        assert "queued in the long lane, position 1 of 1" in r.stderr
        assert "KST at the latest" in r.stderr and "do not retry or give up" in r.stderr
        assert "started after waiting" in r.stderr
    finally:
        _stop(h)
    ran = [e for e in _ledger(tmp_path) if e["label"] == "second"]
    assert ran and ran[0]["outcome"] == "ran" and ran[0]["waited_s"] > 0.5 and ran[0]["lane"] == "long"


def test_no_wait_is_the_only_way_to_get_exit_75(tmp_path):
    h = _holder(tmp_path)
    try:
        r = _run(tmp_path, "run", "--no-wait", "--", "true")
        assert r.returncode == 75, r
        assert "host busy" in r.stderr and "NOT a test failure" in r.stderr
    finally:
        _stop(h)
    assert _run(tmp_path, "run", "--no-wait", "--", "true").returncode == 0


def test_waiters_start_in_arrival_order(tmp_path):
    order = tmp_path / "order"
    h = _holder(tmp_path, seconds=None)
    a = _start(tmp_path, "run", "--label", "a", "--", "sh", "-c", f"echo a >> {order}")
    _queued(tmp_path, "a")
    b = _start(tmp_path, "run", "--label", "b", "--", "sh", "-c", f"echo b >> {order}")
    try:
        _queued(tmp_path, "b")
        _let_go(tmp_path)
        assert a.wait(timeout=40) == 0 and b.wait(timeout=40) == 0
        assert order.read_text().split() == ["a", "b"]
    finally:
        _stop(h, a, b)


def test_one_lane_never_delays_another(tmp_path):
    """Known-bad case: one job (a full suite, a dogfood) held up every other test job on the host."""
    h = _holder(tmp_path, lane="long")
    try:
        assert _run(tmp_path, "run", "--lane", "quick", "--no-wait", "--", "true").returncode == 0
        assert _run(tmp_path, "run", "--lane", "deploy", "--no-wait", "--", "true").returncode == 0
    finally:
        _stop(h)


def test_two_jobs_with_one_exclusive_name_never_run_together(tmp_path):
    two = {"STEADFASTE_LONG_SLOTS": "2"}
    h = _holder(tmp_path, env=two, extra=("--exclusive", "db"))
    try:
        assert _run(tmp_path, "run", "--exclusive", "db", "--no-wait", "--", "true", env=two).returncode == 75
        assert _run(tmp_path, "run", "--no-wait", "--", "true", env=two).returncode == 0   # the other slot is free
    finally:
        _stop(h)


# ── every hold is capped ─────────────────────────────────────────────────────────────────────────────────────────────

# Jobs are looked for host-wide by command line, so each run of this file sleeps for its own odd number of seconds:
# with fixed numbers two runs on one host saw, and killed, each other's children (2026-12-29).
def _nap(seconds):
    return f"{seconds}.{os.getpid():07d}"


def _left(pattern):
    return subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True).stdout.split()


def test_a_job_that_holds_its_slot_for_the_whole_cap_is_stopped(tmp_path):
    nap = f"sleep {_nap(47)}"
    r = _run(tmp_path, "run", "--label", "hog", "--", "sh", "-c", f"{nap} & wait", env={"STEADFASTE_LONG_CAP": "2"})
    assert r.returncode == 124, r
    assert "NOT a test failure" in r.stderr and "--cap" in r.stderr
    assert [e["outcome"] for e in _ledger(tmp_path) if e["label"] == "hog"] == ["capped"]
    left = _left(nap)
    assert not left, f"the capped job's children are still running: {left}"


def test_the_cap_stops_work_that_outlives_the_job_or_left_its_group(tmp_path):
    """The slot is handed on only when the work is gone: a child that ignores SIGTERM after its parent exited,
    and one that moved to a session of its own, would otherwise keep running beside the next job."""
    stubborn, moved = f"sleep {_nap(48)}", f"time.sleep.{_nap(49)}"
    away = f"import os, time; os.setsid(); time.sleep({_nap(49)})"
    script = f"(trap '' TERM; exec {stubborn}) & {PY} -c '{away}' & wait"
    try:
        r = _run(tmp_path, "run", "--label", "hog", "--", "sh", "-c", script,
                 env={"STEADFASTE_LONG_CAP": "2", "STEADFASTE_HEAVY_KILL_GRACE": "1"})
        assert r.returncode == 124, r
        assert not _left(stubborn), "a child that ignores SIGTERM outlived the capped job"
        assert not _left(moved), "a child in its own session outlived the capped job"
    finally:
        subprocess.run(["pkill", "-KILL", "-f", stubborn], check=False)
        subprocess.run(["pkill", "-KILL", "-f", moved], check=False)


def test_a_failed_process_scan_never_counts_as_nothing_left(hs):
    """Known-bad: with no usable `ps` the stop used to return before sending any signal."""
    nap = f"sleep {_nap(45)}"
    child = subprocess.Popen(["sh", "-c", f"trap '' TERM; {nap} & wait"], preexec_fn=lambda: os.setpgid(0, 0))
    try:
        time.sleep(0.5)
        assert hs._stop_tree(child.pid, 1, group=child.pid, reap=child.poll, table=lambda: None) is True
        assert child.poll() is not None, "the job was left running because the scan failed"
        _until(lambda: not _left(nap), "the killed child is gone", seconds=5)
    finally:
        subprocess.run(["pkill", "-KILL", "-f", nap], check=False)
        if child.poll() is None:
            child.kill()
        child.wait()


def test_the_process_scan_reports_failure_instead_of_an_empty_table(hs, monkeypatch):
    assert hs._proc_table(), "the real scan must list processes on this host"
    monkeypatch.setenv("PATH", "/nonexistent")
    assert hs._proc_table() is None


def test_a_library_holder_stops_its_whole_tree_not_only_direct_children(tmp_path):
    nap = f"sleep {_nap(46)}"
    code = (
        "import importlib.util, os, subprocess, sys, time\n"
        f"spec = importlib.util.spec_from_file_location('hsx', {str(LIB)!r})\n"
        "hs = importlib.util.module_from_spec(spec); sys.modules['hsx'] = hs; spec.loader.exec_module(hs)\n"
        f"subprocess.Popen(['sh', '-c', \"(trap '' TERM; exec {nap}) & wait\"])\n"
        "time.sleep(1)\n"
        "hs.HeavySlot('lib', 'long')._stop_children()\n"
        "print('still here')\n")
    try:
        r = subprocess.run([PY, "-c", code.replace("\\n", "\n")], env=_env(tmp_path, STEADFASTE_HEAVY_KILL_GRACE="1"),
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 0 and "still here" in r.stdout, r     # the holder itself is not stopped
        assert not _left(nap), "a grandchild that ignores SIGTERM was left running"
    finally:
        subprocess.run(["pkill", "-KILL", "-f", nap], check=False)


def test_a_hung_deploy_is_stopped_and_the_next_one_runs(tmp_path):
    """Known-bad case: a hung dogfood held the only slot until someone noticed."""
    cap = {"STEADFASTE_DEPLOY_CAP": "3"}
    h = _holder(tmp_path, seconds=60, lane="deploy", label="hung", env=cap)
    try:
        nxt = _run(tmp_path, "run", "--lane", "deploy", "--label", "next", "--", "true", env=cap)
        assert nxt.returncode == 0, nxt
        assert h.wait(timeout=20) == 124
    finally:
        _stop(h)


def test_a_sigkilled_holder_does_not_leak_its_slot(hs, tmp_path):
    code = ("import time,importlib.util as u;s=u.spec_from_file_location('h',%r);m=u.module_from_spec(s);"
            "s.loader.exec_module(m);x=m.HeavySlot('victim',enforce=False);assert x.acquire();"
            "print('ok',flush=True);time.sleep(60)" % str(LIB))
    p = subprocess.Popen([PY, "-c", code], env=_env(tmp_path), stdout=subprocess.PIPE, text=True)
    try:
        assert p.stdout.readline().strip() == "ok"
        assert [h["label"] for h in hs.holders("long")] == ["victim"]     # held while it lives
        os.kill(p.pid, signal.SIGKILL)
        p.wait()
        assert hs.holders("long") == []                                   # the kernel dropped the flock
        assert _run(tmp_path, "run", "--no-wait", "--", "true").returncode == 0
    finally:
        _stop(p)


def test_a_dead_waiter_loses_its_place_and_blocks_nobody(hs, tmp_path):
    """Known-bad case: a queue that remembered a killed waiter would stall everyone behind it."""
    h = _holder(tmp_path, seconds=None)
    w = _start(tmp_path, "run", "--label", "doomed", "--", "true")
    try:
        _queued(tmp_path, "doomed")
        os.kill(w.pid, signal.SIGKILL)
        w.wait()
        assert hs._tickets("long") == []
        assert not list((tmp_path / "slots" / "queue").glob("*.ticket"))
        _let_go(tmp_path)
        assert _run(tmp_path, "run", "--label", "after", "--", "true").returncode == 0
    finally:
        _stop(h, w)


def test_a_waiter_that_is_cancelled_is_recorded_as_abandoned(tmp_path):
    h = _holder(tmp_path)
    w = _start(tmp_path, "run", "--label", "quitter", "--", "true")
    try:
        _queued(tmp_path, "quitter")
        w.terminate()
        assert w.wait(timeout=20) == 130
        assert [e["outcome"] for e in _ledger(tmp_path) if e["label"] == "quitter"] == ["abandoned"]
    finally:
        _stop(h, w)


# ── the marker ───────────────────────────────────────────────────────────────────────────────────────────────────────

def test_marker_honoured_only_for_a_live_locked_slot(hs, monkeypatch):
    s = hs.HeavySlot("parent", enforce=False)
    assert s.acquire()
    monkeypatch.setenv(hs.MARK, s.marker())
    assert hs.held_by_parent()
    monkeypatch.setenv(hs.MARK, f"{s.path}|{os.getpid() + 1}")      # wrong pid
    assert not hs.held_by_parent()
    monkeypatch.setenv(hs.MARK, "/etc/passwd|1")                    # forged path outside the slot dir
    assert not hs.held_by_parent()
    monkeypatch.setenv(hs.MARK, "1")                                # a bare boolean bypasses nothing
    assert not hs.held_by_parent()
    monkeypatch.setenv(hs.MARK, s.marker())
    s.release()
    assert not hs.held_by_parent()                                  # stale: the slot is no longer locked


def test_nested_run_is_not_charged_twice(tmp_path):
    r = _run(tmp_path, "run", "--", PY, str(LIB), "run", "--no-wait", "--", "true")
    assert r.returncode == 0, r                                      # a second slot would have been refused (75)


def test_held_is_true_only_under_a_real_slot(tmp_path):
    assert _run(tmp_path, "held").returncode == 1
    assert _run(tmp_path, "held", env={"STEADFASTE_HEAVY_SLOT_HELD": "1"}).returncode == 1   # forged
    assert _run(tmp_path, "run", "--", PY, str(LIB), "held").returncode == 0                 # real


def test_marker_copied_from_an_unrelated_holder_bypasses_nothing(tmp_path):
    """Known-bad case (ADV-15639-1): `status` prints a live holder's pid; copying it with the slot path into the
    marker must not let an unrelated process skip the limit."""
    h = _holder(tmp_path)
    try:
        forged = {"STEADFASTE_HEAVY_SLOT_HELD": f"{tmp_path / 'slots' / 'long-0.lock'}|{h.pid}"}
        assert _run(tmp_path, "held", env=forged).returncode == 1
        assert _run(tmp_path, "run", "--no-wait", "--", "true", env=forged).returncode == 75
    finally:
        _stop(h)


def test_child_exit_code_is_returned(tmp_path):
    assert _run(tmp_path, "run", "--", "sh", "-c", "exit 3").returncode == 3


# ── priority: only when the operator asks ────────────────────────────────────────────────────────────────────────────

def test_next_priority_goes_to_the_front_of_the_queue(tmp_path):
    order = tmp_path / "order"
    h = _holder(tmp_path, seconds=None)
    a = _start(tmp_path, "run", "--label", "a", "--", "sh", "-c", f"echo a >> {order}")
    _queued(tmp_path, "a")
    b = _start(tmp_path, "run", "--label", "b", "--priority", "next", "--", "sh", "-c", f"echo b >> {order}")
    try:
        _queued(tmp_path, "b")
        _let_go(tmp_path)
        assert a.wait(timeout=40) == 0 and b.wait(timeout=40) == 0
        assert order.read_text().split() == ["b", "a"]
        assert h.wait(timeout=20) == 0                                # next never touches the running job
    finally:
        _stop(h, a, b)
    assert [e.get("prio") for e in _ledger(tmp_path) if e["label"] == "b"] == ["next"]   # every use is on record


def test_promote_moves_a_queued_job_to_the_front(tmp_path):
    order = tmp_path / "order"
    h = _holder(tmp_path, seconds=None)
    a = _start(tmp_path, "run", "--label", "a", "--", "sh", "-c", f"echo a >> {order}")
    _queued(tmp_path, "a")
    b = _start(tmp_path, "run", "--label", "b", "--", "sh", "-c", f"echo b >> {order}")
    try:
        _queued(tmp_path, "b")
        moved = _run(tmp_path, "promote", str(b.pid))
        assert moved.returncode == 0 and "front of its queue" in moved.stdout, moved
        assert _run(tmp_path, "promote", "999999").returncode == 1    # not queued: says so, changes nothing
        _let_go(tmp_path)
        assert a.wait(timeout=40) == 0 and b.wait(timeout=40) == 0
        assert order.read_text().split() == ["b", "a"]
    finally:
        _stop(h, a, b)
    assert any(e["outcome"] == "promoted" and e["label"] == "b" for e in _ledger(tmp_path))


def _counting(tmp_path, name):
    """A job that records every start, so a rerun after a bump can be counted. Runs until _let_go."""
    return ["sh", "-c", f"echo {name} >> {tmp_path / 'starts'}; {_until_let_go(tmp_path)}"]


def _starts(tmp_path):
    f = tmp_path / "starts"
    return f.read_text().split() if f.exists() else []


def _top_that_has_to_wait(tmp_path, lane):
    """A top-priority job that finds nothing to bump queues until the running job is let go. Returns its stderr."""
    top = _start(tmp_path, "run", "--lane", lane, "--label", "waits", "--priority", "top", "--", "true")
    try:
        _queued(tmp_path, "waits", lane)
        time.sleep(0.5)                     # several looks at the queue: long enough for a wrong bump to show
        _let_go(tmp_path)
        _out, err = top.communicate(timeout=40)
        assert top.returncode == 0, err
        return err
    finally:
        _stop(top)


def test_top_priority_bumps_the_most_recently_started_job_which_reruns_itself(tmp_path):
    two = {"STEADFASTE_LONG_SLOTS": "2"}
    old = _start(tmp_path, "run", "--label", "old", "--", *_counting(tmp_path, "old"), env=two)
    _until(lambda: _starts(tmp_path) == ["old"], "old started")
    time.sleep(0.2)
    new = _start(tmp_path, "run", "--label", "new", "--", *_counting(tmp_path, "new"), env=two)
    try:
        _until(lambda: _starts(tmp_path) == ["old", "new"], "new started")
        began = time.monotonic()
        top = _run(tmp_path, "run", "--label", "urgent", "--priority", "top", "--", "true", env=two)
        assert top.returncode == 0, top
        assert time.monotonic() - began < 5, "the top job waited for a job to finish instead of bumping one"
        assert "asked 'new'" in top.stderr
        _until(lambda: _starts(tmp_path) == ["old", "new", "new"], "the bumped job started again")
        _let_go(tmp_path)
        assert new.wait(timeout=40) == 0                               # the bumped job reran by itself and passed
        assert old.wait(timeout=40) == 0
        assert _starts(tmp_path) == ["old", "new", "new"]              # only the newest lost its work
        assert "was bumped" in new.stderr.read() and "was bumped" not in old.stderr.read()
    finally:
        _stop(old, new)
    assert [e["label"] for e in _ledger(tmp_path) if e["outcome"] == "bumped"] == ["new"]


def test_a_job_is_never_bumped_twice(tmp_path):
    job = _start(tmp_path, "run", "--label", "job", "--", *_counting(tmp_path, "job"))
    try:
        _until(lambda: _starts(tmp_path) == ["job"], "job started")
        assert _run(tmp_path, "run", "--label", "t1", "--priority", "top", "--", "true").returncode == 0
        _until(lambda: _starts(tmp_path) == ["job", "job"], "the bumped job started again")
        assert "no running job in the long lane can be bumped" in _top_that_has_to_wait(tmp_path, "long")
        assert job.wait(timeout=40) == 0
        assert _starts(tmp_path) == ["job", "job"]
    finally:
        _stop(job)


def test_promoting_a_bumped_job_does_not_make_it_bumpable_again(tmp_path):
    job = _start(tmp_path, "run", "--label", "job", "--", *_counting(tmp_path, "job"))
    t1 = None
    try:
        _until(lambda: _starts(tmp_path) == ["job"], "job started")
        t1 = _start(tmp_path, "run", "--label", "t1", "--priority", "top", "--", "sleep", "2")
        _queued(tmp_path, "job")                                       # bumped, waiting behind t1
        assert _run(tmp_path, "promote", str(job.pid)).returncode == 0
        _until(lambda: _starts(tmp_path) == ["job", "job"], "the bumped job started again")
        assert "no running job in the long lane can be bumped" in _top_that_has_to_wait(tmp_path, "long")
        assert job.wait(timeout=40) == 0
        assert _starts(tmp_path) == ["job", "job"]
    finally:
        _stop(job, *([t1] if t1 else []))


def test_a_deploy_is_never_bumped(tmp_path):
    dep = _start(tmp_path, "run", "--lane", "deploy", "--label", "dep", "--", *_counting(tmp_path, "dep"))
    try:
        _until(lambda: _starts(tmp_path) == ["dep"], "deploy started")
        _top_that_has_to_wait(tmp_path, "deploy")
        assert dep.wait(timeout=30) == 0
        assert _starts(tmp_path) == ["dep"]                            # ran once, to the end
    finally:
        _stop(dep)


# ── status and the wait check ────────────────────────────────────────────────────────────────────────────────────────

def test_status_check_fails_on_long_waits_and_on_a_holder_past_its_cap(hs, tmp_path):
    assert _run(tmp_path, "status", "--check").returncode == 0
    slots = tmp_path / "slots"
    slots.mkdir(exist_ok=True)
    now = round(time.time())
    (slots / "ledger.jsonl").write_text("".join(
        json.dumps({"ts": now, "lane": "long", "label": "x", "waited_s": 1000, "outcome": "ran"}) + "\n"
        for _ in range(5)))
    r = _run(tmp_path, "status", "--check")
    assert r.returncode == 1 and "PROBLEM long: p95 wait" in r.stdout, r          # known-bad: waits are long again
    (slots / "ledger.jsonl").unlink()
    s = hs.HeavySlot("stuck", "long", enforce=False)
    assert s.acquire()
    try:
        info = json.loads(s.path.read_text())
        info["start"] -= info["cap"] + 100
        s.path.write_text(json.dumps(info))
        r = _run(tmp_path, "status", "--check")
        assert r.returncode == 1 and "past its" in r.stdout, r
    finally:
        s.release()


# ── the pytest plugin picks the lane and never gives up ──────────────────────────────────────────────────────────────

def _mini_repo(tmp_path, with_lib=True, body="def test_ok():\n    assert True\n", ini=""):
    root = tmp_path / "repo"
    (root / "ops/scripts/lib").mkdir(parents=True)
    if with_lib:
        (root / "ops/scripts/lib/heavy-slot.py").symlink_to(LIB)
    (root / "pytest.ini").write_text("[pytest]\naddopts = -p fleet_pytest_progress\n" + ini)
    (root / "test_ok.py").write_text(body)
    return root


def _pytest_env(tmp_path, **extra):
    # HOME is moved so a deployed module is never found by accident; pytest itself may live in the user site-packages
    # under the real HOME, so its directory goes on the path explicitly.
    path = os.pathsep.join([str(REPO / "tests/plugins"), str(Path(pytest.__file__).resolve().parent.parent)])
    return _env(tmp_path, PYTHONPATH=path, HOME=str(tmp_path / "home"),
                STEADFASTE_PROGRESS_FILE=str(tmp_path / "p.json"), STEADFASTE_PROGRESS_HISTORY=str(tmp_path / "h.json"),
                **extra)


def _pytest(root, tmp_path, *args, **extra):
    r = subprocess.run([PY, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args, str(root)],
                       env=_pytest_env(tmp_path, **extra), capture_output=True, text=True, timeout=110, cwd=root)
    r.out = r.stdout + r.stderr
    return r


def _pytest_let_through(root, tmp_path, queued_for, *args):
    """A pytest run that queues behind a _holder(seconds=None), which ends `queued_for` seconds after that."""
    with ThreadPoolExecutor(1) as pool:
        run = pool.submit(_pytest, root, tmp_path, *args)
        try:
            _queued(tmp_path, "pytest:repo")
            time.sleep(queued_for)
        finally:
            _let_go(tmp_path)
        return run.result()


def test_lane_choice_is_quick_only_when_the_recorded_durations_say_so():
    pp = _load(PLUGIN, "progress_plugin_under_test")
    ids = [f"t.py::t{i}" for i in range(10)]
    known = {i: 1.0 for i in ids}
    assert pp.choose_lane(ids, known)[0] == "quick"
    assert pp.choose_lane(ids, {i: 13.0 for i in ids})[0] == "long"                  # 130 s > 120 s
    # Known-bad (2026-12-24): a NEW test file (no recorded durations) went to the long lane and queued behind full
    # suites while the quick lane was empty. Unknown tests are now counted high instead of sending the run long.
    assert pp.choose_lane(ids, {})[0] == "quick"                                     # 10 new tests at 2 s each
    assert pp.choose_lane([f"t.py::t{i}" for i in range(100)], {})[0] == "long"      # 100 new tests: 200 s
    other = {f"o.py::t{i}": 0.01 for i in range(99)}
    assert pp.choose_lane(ids, {**other, "o.py::slow": 30.0})[0] == "quick"          # p95 is small: floor 1 s each
    assert pp.choose_lane(ids, {f"o.py::t{i}": 13.0 for i in range(20)})[0] == "long"  # recorded tests are slow: 130 s
    assert "10 of 10 tests without a recorded duration" in pp.choose_lane(ids, {})[1]
    assert pp.choose_lane(ids, {i: 1.0 for i in ids[:9]})[0] == "quick"              # 10% unknown: file median
    assert pp.choose_lane(ids, {i: 14.0 for i in ids[:9]})[0] == "long"              # 9*14 + median 14 > 120
    assert pp.choose_lane(ids, known, forced="long")[0] == "long"
    assert pp.choose_lane(ids, known, capped_recently=True)[0] == "long"
    assert pp.selection_key(ids) == pp.selection_key(reversed(ids)) != pp.selection_key(ids[:9])


def test_a_worktree_without_history_reads_the_main_checkouts(tmp_path):
    pp = _load(PLUGIN, "progress_plugin_under_test")
    main, wt = tmp_path.joinpath("main"), tmp_path.joinpath("wt")
    main.joinpath(".git", "worktrees", "wt").mkdir(parents=True)
    wt.mkdir()
    wt.joinpath(".git").write_text(f"gitdir: {main}/.git/worktrees/wt\n")
    assert pp.default_history_file(wt) == wt.joinpath(".pytest_durations.json")      # the main checkout has none either
    main.joinpath(".pytest_durations.json").write_text("{}")
    assert pp.default_history_file(wt) == main.joinpath(".pytest_durations.json")
    wt.joinpath(".pytest_durations.json").write_text("{}")
    assert pp.default_history_file(wt) == wt.joinpath(".pytest_durations.json")      # its own wins
    assert pp.default_history_file(main) == main.joinpath(".pytest_durations.json")


def test_pytest_takes_the_quick_lane_for_a_new_test_and_the_long_lane_when_forced(tmp_path):
    root = _mini_repo(tmp_path)
    first = _pytest(root, tmp_path)
    assert first.returncode == 0 and "1 passed" in first.out, first.out
    assert "1 tests, quick lane (estimated" in first.out and "1 of 1 tests without a recorded duration" in first.out
    second = _pytest(root, tmp_path)
    assert second.returncode == 0 and "1 tests, quick lane (estimated" in second.out, second.out
    forced = _pytest(root, tmp_path, "--fleet-lane=long")
    assert forced.returncode == 0 and "long lane (--fleet-lane=long)" in forced.out, forced.out
    lanes = [e["lane"] for e in _ledger(tmp_path)]
    assert lanes == ["quick", "quick", "long"], lanes


# What a pytest-xdist controller does, without needing xdist installed: with -n it answers pytest_collection itself,
# so the controller collects nothing and pytest_collection_finish never fires there.
_XDIST_LIKE_CONFTEST = (
    "def pytest_addoption(parser):\n"
    "    parser.addoption('--numprocesses', dest='numprocesses', default=None)   # xdist's long name for -n\n"
    "def pytest_collection(session):\n"
    "    if session.config.getoption('numprocesses'):\n"
    "        return True\n"
    "def pytest_runtestloop(session):\n"
    "    if session.config.getoption('numprocesses'):\n"
    "        return True\n")


def test_a_parallel_run_whose_controller_never_collects_still_takes_one_long_slot(tmp_path):
    """Known-bad case (ADV-17422-1): the slot was taken only after collection, so a `-n` run took none at all."""
    root = _mini_repo(tmp_path)
    (root / "conftest.py").write_text(_XDIST_LIKE_CONFTEST)
    # Where pytest-xdist is installed (the CI box) it owns --numprocesses and the stand-in could not register it:
    # the real plugin is kept out of these two runs. Without xdist the flag does nothing.
    plain = _pytest(root, tmp_path, "-p", "no:xdist")   # control: the stand-in changes nothing without -n
    assert plain.returncode == 0 and "1 tests, quick lane" in plain.out, plain.out
    assert [e["lane"] for e in _ledger(tmp_path)] == ["quick"]
    parallel = _pytest(root, tmp_path, "-p", "no:xdist", "--numprocesses", "2")
    assert "1 passed" not in parallel.out, parallel.out          # the stand-in really did suppress collection
    assert "parallel run, long lane" in parallel.out, parallel.out
    assert [e["lane"] for e in _ledger(tmp_path)] == ["quick", "long"], _ledger(tmp_path)


def test_a_parallel_worker_takes_no_slot_of_its_own():
    pp = _load(PLUGIN, "progress_plugin_parallel_probe")

    class Opt:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    class Cfg:
        def __init__(self, worker=False, **kw):
            self.option = Opt(**kw)
            if worker:
                self.workerinput = {}

    assert pp.is_parallel_controller(Cfg(numprocesses=2)) is True
    assert pp.is_parallel_controller(Cfg(numprocesses=None, dist="load")) is True
    assert pp.is_parallel_controller(Cfg(numprocesses=2, worker=True)) is False
    assert pp.is_parallel_controller(Cfg(numprocesses=0, dist="no")) is False
    assert pp.is_parallel_controller(Cfg()) is False


def test_pytest_queues_behind_a_full_lane_and_then_runs(tmp_path):
    """Known-bad case (the operator's complaint): the old plugin exited 75 here and the tests never ran."""
    root = _mini_repo(tmp_path)
    h = _holder(tmp_path, seconds=None)
    try:
        r = _pytest_let_through(root, tmp_path, 0, "--fleet-lane=long")
        assert r.returncode == 0 and "1 passed" in r.out, r.out
        assert "queued in the long lane" in r.out and "started after waiting" in r.out
    finally:
        _stop(h)


def test_time_spent_queued_does_not_count_against_the_run_limit(tmp_path):
    """Known-bad case: with the limit running from pytest_configure, a 2.5 s queue under a 2 s limit ends in exit 124
    before a single test starts: waited, then killed, never ran."""
    root = _mini_repo(tmp_path, ini="fleet_run_timeout = 2\n")
    shutil.copy(REPO / "conftest.py", root / "conftest.py")
    h = _holder(tmp_path, seconds=None)
    try:
        r = _pytest_let_through(root, tmp_path, 2.5, "-p", "no:timeout", "--fleet-lane=long")
        assert r.returncode == 0 and "1 passed" in r.out, r.out
        assert "queued in the long lane" in r.out
    finally:
        _stop(h)


def test_collect_only_takes_no_slot(tmp_path):
    root = _mini_repo(tmp_path)
    h = _holder(tmp_path)
    try:
        began = time.monotonic()
        r = _pytest(root, tmp_path, "--collect-only")
        assert r.returncode == 0 and "queued" not in r.out, r.out
        assert time.monotonic() - began < 20
    finally:
        _stop(h)


NAPPING = "import os, time\n\ndef test_ok():\n    time.sleep(float(os.environ.get('NAP', '0')))\n"


def test_a_quick_run_that_hits_the_cap_is_stopped_and_its_rerun_goes_long(tmp_path):
    root = _mini_repo(tmp_path, body=NAPPING)
    (tmp_path / "h.json").write_text(json.dumps({"test_ok.py::test_ok": 0.1}))     # history says quick
    capped = _pytest(root, tmp_path, NAP="60", STEADFASTE_QUICK_CAP="2")
    assert capped.returncode == 124, capped.out
    assert "quick lane" in capped.out and "NOT a test failure" in capped.out
    again = _pytest(root, tmp_path, STEADFASTE_QUICK_CAP="2")
    assert again.returncode == 0 and "1 passed" in again.out, again.out
    assert "long lane (this selection hit the quick lane's cap in the last 24 h)" in again.out
    assert [(e["lane"], e["outcome"]) for e in _ledger(tmp_path)] == [("quick", "capped"), ("long", "ran")]


def test_a_bumped_pytest_run_starts_again_by_itself_and_passes(tmp_path):
    # The interrupted test leaves what a real one can: a patched environment (here the slot directory, which
    # would take the rerun out of the host limit) and an armed per-test alarm (which would kill the rerun).
    body = ("import os, signal, time\n\ndef test_ok():\n"
            f"    open({str(tmp_path / 'starts')!r}, 'a').write('run\\n')\n"
            f"    if len(open({str(tmp_path / 'starts')!r}).read().split()) == 1:\n"
            f"        os.environ['STEADFASTE_HEAVY_SLOT_DIR'] = {str(tmp_path / 'elsewhere')!r}\n"
            "        os.environ['LEAKED_BY_TEST'] = '1'\n"
            "        signal.signal(signal.SIGALRM, lambda *a: None)\n"
            "        signal.setitimer(signal.ITIMER_REAL, 3)\n"
            "    assert len(open(" + repr(str(tmp_path / 'starts')) + ").read().split()) == 1 "
            "or 'LEAKED_BY_TEST' not in os.environ\n"
            # The first run waits to be bumped; the rerun lasts until that alarm would have gone off.
            "    time.sleep(60 if 'LEAKED_BY_TEST' in os.environ else 3.5)\n")
    root = _mini_repo(tmp_path, body=body)
    p = subprocess.Popen([PY, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--fleet-lane=long", str(root)], cwd=root,
                         env=_pytest_env(tmp_path), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        _until(lambda: _starts(tmp_path) == ["run"], "the test started")
        top = _run(tmp_path, "run", "--label", "urgent", "--priority", "top", "--", "true")
        assert top.returncode == 0 and "asked 'pytest:repo'" in top.stderr, top
        out = p.communicate(timeout=90)[0]
        assert p.returncode == 0 and "1 passed" in out, out            # the rerun's own output reaches the caller
        assert "was bumped" in out and "restarting this pytest run" in out
        assert _starts(tmp_path) == ["run", "run"]
    finally:
        _stop(p)
    assert [e["outcome"] for e in _ledger(tmp_path) if e["label"] == "pytest:repo"] == ["bumped", "ran"]


def test_pytest_without_the_module_says_so_and_still_runs(tmp_path):
    root = _mini_repo(tmp_path, with_lib=False)
    r = _pytest(root, tmp_path)
    assert r.returncode == 0, r.out
    assert "running unguarded" in r.out


def test_pytest_with_a_module_from_before_the_lanes_says_so_and_still_runs(tmp_path):
    """Known-bad case: a repo updated before the host was; the old module has another API and crashed the run."""
    root = _mini_repo(tmp_path, with_lib=False)
    (root / "ops/scripts/lib/heavy-slot.py").write_text(
        "MARK = 'STEADFASTE_HEAVY_SLOT_HELD'\n\nclass HeavySlot:\n    pass\n\ndef held_by_parent():\n    return False\n")
    r = _pytest(root, tmp_path)
    assert r.returncode == 0 and "1 passed" in r.out, r.out
    assert "older than this plugin" in r.out


def test_pytest_under_a_held_marker_takes_no_second_slot(tmp_path):
    root = _mini_repo(tmp_path)
    r = subprocess.run([PY, str(LIB), "run", "--", PY, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(root)],
                       env=_pytest_env(tmp_path), capture_output=True, text=True, timeout=110, cwd=root)
    assert r.returncode == 0, r.stdout + r.stderr                      # one slot total, held by the wrapper
    assert len(_ledger(tmp_path)) == 1


def test_two_runs_in_one_checkout_keep_their_own_status_and_both_durations(tmp_path):
    """Known-bad case: two sessions in one repo overwrote each other's progress file and durations history."""
    body = ("import os\n\ndef test_ok():\n"
            "    mine = os.environ['STEADFASTE_PROGRESS_FILE'][:-len('.json')] + f'.{os.getpid()}.json'\n"
            "    assert os.path.exists(mine), mine\n")
    root = _mini_repo(tmp_path, body=body)
    (tmp_path / "p.999999.json").write_text("{}")                      # left by a run that was killed
    r = _pytest(root, tmp_path)
    assert r.returncode == 0 and "1 passed" in r.out, r.out
    assert [f.name for f in tmp_path.glob("p*.json")] == ["p.json"]    # own copy removed, dead run's copy pruned
    pp = _load(PLUGIN, "progress_plugin_under_test")
    hist = tmp_path / "merge.json"
    pp.merge_durations(hist, {"a::1": 1.0}, {})
    pp.merge_durations(hist, {"b::1": 2.0}, {})                        # a run that loaded its history before a::1
    assert json.loads(hist.read_text()) == {"a::1": 1.0, "b::1": 2.0}
    assert not list(tmp_path.glob("merge.json.*.tmp"))


# ── consumers + doctor ──────────────────────────────────────────────────────────────────────────────────────────────

def test_dogfood_queues_in_the_deploy_lane_and_a_forged_variable_does_not_skip_it(tmp_path):
    """Known-bad case (ADV-15639-1): a forged marker, or the old private variable, must not skip the slot."""
    home = tmp_path / "home"
    (home / "steadfaste-fleet/ops/scripts/lib").mkdir(parents=True)
    (home / "steadfaste-fleet/ops/scripts/lib/heavy-slot.py").symlink_to(LIB)
    h = _holder(tmp_path, lane="deploy")
    d = subprocess.Popen(["bash", str(REPO / "ops/scripts/fleet-dogfood.sh"), "--doctor-only"],
                         env=_env(tmp_path, HOME=str(home), STEADFASTE_DOGFOOD_SLOTTED="1",
                                  STEADFASTE_HEAVY_SLOT_HELD="/forged|1"),
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        _queued(tmp_path, "dogfood", lane="deploy")
        assert d.poll() is None                                        # waiting its turn, not running, not refused
        long_lane = _status(tmp_path)["long"]
        assert not long_lane["holders"] and not long_lane["queue"]     # a dogfood never occupies a test lane
    finally:
        _stop(d, h)


def test_dogfood_and_plugin_reference_the_module():
    dogfood = (REPO / "ops/scripts/fleet-dogfood.sh").read_text()
    assert "heavy-slot.py" in dogfood and "run --lane deploy --label dogfood" in dogfood
    assert "heavy-slot.py" in PLUGIN.read_text()
    assert PLUGIN.read_text() == (
        REPO / "skills/software-development/change-test-loop/templates/fleet_pytest_progress.py").read_text()
    assert "lib/heavy-slot.py" in (REPO / "ops/scripts/fleet-update.sh").read_text()


def test_the_rules_agents_read_match_the_scheduler():
    """The instruction files must not send an agent back to 'exit 75: wait and retry'."""
    for path in ("AGENTS.md", "skills/software-development/change-test-loop/SKILL.md"):
        text = (REPO / path).read_text()
        assert "wait and retry" not in text and "retry later" not in text, path
        assert "max(1, cpus/4)" not in text, path
        assert "only when the operator asks" in text, path
    hs_text = LIB.read_text()
    assert "STEADFASTE_HEAVY_WAIT" not in hs_text and "STEADFASTE_HEAVY_SLOTS" not in hs_text


def test_doctor_fails_without_the_module_and_warns_when_jobs_wait_too_long(monkeypatch, tmp_path):
    sys.path.insert(0, str(REPO / "ops/scripts/manage"))
    import fleet_doctor.checks as chk
    from fleet_doctor.results import Results
    monkeypatch.setattr(chk, "HOME", tmp_path)
    monkeypatch.setenv("STEADFASTE_HEAVY_SLOT_DIR", str(tmp_path / "slots"))

    def status():
        res = Results()
        chk.check_heavy_slot_guard(res)
        return {c["name"]: c["status"] for c in res.checks}["Heavy-job slot guard"]

    assert status() == "FAIL"
    (tmp_path / ".steadfaste-fleet/scripts/lib").mkdir(parents=True)
    lib = tmp_path / ".steadfaste-fleet/scripts/lib/heavy-slot.py"
    lib.write_text("")
    assert status() == "WARN"                                          # an old or empty module: lanes unreadable
    lib.unlink()
    lib.symlink_to(LIB)
    assert status() == "PASS"
    (tmp_path / "slots").mkdir(exist_ok=True)
    (tmp_path / "slots" / "ledger.jsonl").write_text("".join(
        json.dumps({"ts": round(time.time()), "lane": "quick", "label": "x", "waited_s": 400, "outcome": "ran"}) + "\n"
        for _ in range(5)))
    assert status() == "WARN"                                          # known-bad: quick jobs waiting minutes


# Friction fix (cycle 17890): every ledger row names the repo it ran for, so the doctor can tell whose suite capped.
def _git_run(path, *args):
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="t",
               GIT_COMMITTER_NAME="t", GIT_AUTHOR_EMAIL="t@e.x", GIT_COMMITTER_EMAIL="t@e.x")
    subprocess.run(["git", *args], cwd=path, env=env, check=True, capture_output=True)


def test_repo_identity_is_stable_across_worktrees_and_empty_outside_git(tmp_path):
    hs = _load()
    main = tmp_path / "myrepo"
    main.mkdir()
    _git_run(main, "init", "-q", "-b", "main")
    (main / "f").write_text("x")
    _git_run(main, "add", "f")
    _git_run(main, "commit", "-q", "-m", "one")
    wt = tmp_path / "some-other-dirname"
    _git_run(main, "worktree", "add", "-q", str(wt))
    assert hs.repo_identity(str(main)) == "myrepo"
    assert hs.repo_identity(str(wt)) == "myrepo", "a linked worktree has the same identity as its repo"
    plain = tmp_path / "plain"
    plain.mkdir()
    assert hs.repo_identity(str(plain)) == "", "known-bad: outside git the identity is empty, never a guess"


def test_ledger_rows_carry_the_repo(tmp_path, monkeypatch):
    hs = _load()
    monkeypatch.setattr(hs, "repo_identity", lambda cwd=None: "myrepo")
    hs._ledger({"lane": "long", "outcome": "ran"}, base=tmp_path)
    row = json.loads((tmp_path / "ledger.jsonl").read_text().splitlines()[-1])
    assert row["repo"] == "myrepo"


def test_a_clone_under_another_name_has_the_same_identity(tmp_path):
    hs = _load()
    origin = tmp_path / "foo.git"
    origin.mkdir()
    _git_run(origin, "init", "-q", "--bare", "-b", "main")
    clone = tmp_path / "foo-2"
    _git_run(tmp_path, "clone", "-q", str(origin), str(clone))
    assert hs.repo_identity(str(clone)) == "foo", "known-bad: a renamed clone must not look like another repo"
