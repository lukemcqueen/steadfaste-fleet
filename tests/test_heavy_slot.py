"""Host-wide heavy-job slots (operator 2026-12-18: do not saturate the shared dev host).

Every test uses its own slot directory (STEADFASTE_HEAVY_SLOT_DIR), a clean marker and a short wait, so none of them
touches the live host slots or inherits the slot the surrounding pytest run holds. Known-bad cases: a full host refuses
(exit 75), a stale or forged marker bypasses nothing, a SIGKILLed holder does not leak its slot.
"""
from __future__ import annotations

import importlib.util
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
LIB = REPO / "ops/scripts/lib/heavy-slot.py"
PY = sys.executable


def _load():
    spec = importlib.util.spec_from_file_location("heavy_slot_under_test", LIB)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def hs(tmp_path, monkeypatch):
    monkeypatch.setenv("STEADFASTE_HEAVY_SLOT_DIR", str(tmp_path / "slots"))
    monkeypatch.setenv("STEADFASTE_HEAVY_SLOTS", "1")
    monkeypatch.setenv("STEADFASTE_HEAVY_WAIT", "1")
    monkeypatch.setenv("STEADFASTE_HEAVY_LOAD_WAIT", "0")
    monkeypatch.delenv("STEADFASTE_HEAVY_SLOT_HELD", raising=False)
    return _load()


def _env(tmp_path, **extra):
    env = {k: v for k, v in os.environ.items()
           if k not in ("STEADFASTE_HEAVY_SLOT_HELD", "STEADFASTE_PROGRESS_ACTIVE", "STEADFASTE_HEAVY_SLOT_OFF")}
    env.update(STEADFASTE_HEAVY_SLOT_DIR=str(tmp_path / "slots"), STEADFASTE_HEAVY_SLOTS="1",
               STEADFASTE_HEAVY_WAIT="1", STEADFASTE_HEAVY_LOAD_WAIT="0")
    env.update(extra)
    return env


def _run(tmp_path, *args, **kw):
    return subprocess.run([PY, str(LIB), *args], env=_env(tmp_path, **kw.pop("env", {})),
                          capture_output=True, text=True, timeout=60, **kw)


def _holder(tmp_path, seconds=30):
    p = subprocess.Popen([PY, str(LIB), "run", "--label", "holder", "--", "sleep", str(seconds)],
                         env=_env(tmp_path), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    for _ in range(100):
        if "holder" in _run(tmp_path, "status").stdout:
            return p
        time.sleep(0.1)
    p.kill()
    raise AssertionError("holder never took the slot")


def test_full_host_refuses_with_exit_75(tmp_path):
    """Known-bad case: every slot taken, so the next heavy job is refused rather than piled on."""
    h = _holder(tmp_path)
    try:
        r = _run(tmp_path, "run", "--label", "second", "--", "true")
        assert r.returncode == 75, r
        assert "host busy" in r.stderr and "NOT a test failure" in r.stderr
    finally:
        h.kill()
        h.wait()


def test_slot_is_free_again_after_holder_exits(tmp_path):
    h = _holder(tmp_path, seconds=1)
    h.wait(timeout=30)
    assert _run(tmp_path, "run", "--", "true").returncode == 0


def test_sigkilled_holder_does_not_leak_its_slot(hs, tmp_path):
    code = ("import sys,time;sys.path.insert(0,%r);import importlib.util as u;"
            "s=u.spec_from_file_location('h',%r);m=u.module_from_spec(s);s.loader.exec_module(m);"
            "x=m.HeavySlot('victim');assert x.acquire(1);print('ok',flush=True);time.sleep(60)" % (str(LIB.parent), str(LIB)))
    p = subprocess.Popen([PY, "-c", code], env=_env(tmp_path), stdout=subprocess.PIPE, text=True)
    assert p.stdout.readline().strip() == "ok"
    assert not hs.HeavySlot("x").try_acquire()          # held while it lives
    os.kill(p.pid, signal.SIGKILL)
    p.wait()
    s = hs.HeavySlot("after")
    assert s.try_acquire()                              # the kernel dropped the flock
    s.release()


def test_marker_honoured_only_for_a_live_locked_slot(hs, monkeypatch):
    s = hs.HeavySlot("parent")
    assert s.acquire(1)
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
    r = _run(tmp_path, "run", "--", PY, str(LIB), "run", "--", "true")
    assert r.returncode == 0, r


def test_slot_held_while_child_runs_and_a_daemon_child_does_not_keep_it(hs, tmp_path):
    p = subprocess.Popen([PY, str(LIB), "run", "--", "sh", "-c", "sleep 30 & sleep 1"],
                         env=_env(tmp_path), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for _ in range(50):
            if hs.HeavySlot().holders():
                break
            time.sleep(0.1)
        assert hs.HeavySlot().holders()                  # held while the child runs
        p.wait(timeout=30)
        s = hs.HeavySlot("after")
        assert s.try_acquire()                           # the leftover `sleep 30` holds nothing
        s.release()
    finally:
        subprocess.run(["pkill", "-f", "sleep 30"], check=False)


def test_held_is_true_only_under_a_real_slot(tmp_path):
    assert _run(tmp_path, "held").returncode == 1
    assert _run(tmp_path, "held", env={"STEADFASTE_HEAVY_SLOT_HELD": "1"}).returncode == 1   # forged
    assert _run(tmp_path, "run", "--", PY, str(LIB), "held").returncode == 0                 # real


def test_marker_copied_from_an_unrelated_holder_bypasses_nothing(tmp_path):
    """Known-bad case (ADV-15639-1): `status` prints a live holder's pid; copying it with the slot path into the
    marker must not let an unrelated process skip the limit."""
    h = _holder(tmp_path)
    try:
        forged = {"STEADFASTE_HEAVY_SLOT_HELD": f"{tmp_path / 'slots' / 'slot-0.lock'}|{h.pid}"}
        assert _run(tmp_path, "held", env=forged).returncode == 1
        r = _run(tmp_path, "run", "--", "true", env=forged)
        assert r.returncode == 75, r
    finally:
        h.kill()
        h.wait()


def test_dogfood_cannot_be_unslotted_by_a_forged_variable(tmp_path):
    """Known-bad case (ADV-15639-1): a forged marker, or the old private variable, must not skip the slot."""
    home = tmp_path / "home"
    (home / "steadfaste-fleet/ops/scripts/lib").mkdir(parents=True)
    (home / "steadfaste-fleet/ops/scripts/lib/heavy-slot.py").symlink_to(LIB)
    h = _holder(tmp_path)
    try:
        r = subprocess.run(["bash", str(REPO / "ops/scripts/fleet-dogfood.sh"), "--doctor-only"],
                           env=_env(tmp_path, HOME=str(home), STEADFASTE_DOGFOOD_SLOTTED="1",
                                    STEADFASTE_HEAVY_SLOT_HELD="/forged|1"),
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 75, r.stdout + r.stderr
        assert "host busy" in r.stderr
    finally:
        h.kill()
        h.wait()


def test_child_exit_code_is_returned(tmp_path):
    assert _run(tmp_path, "run", "--", "sh", "-c", "exit 3").returncode == 3


# ── the pytest plugin enforces it, with no one asked ─────────────────────────────────────────────────────────────────

def _mini_repo(tmp_path, with_lib=True):
    root = tmp_path / "repo"
    (root / "ops/scripts/lib").mkdir(parents=True)
    if with_lib:
        (root / "ops/scripts/lib/heavy-slot.py").symlink_to(LIB)
    (root / "pytest.ini").write_text("[pytest]\naddopts = -p fleet_pytest_progress\n")
    (root / "test_ok.py").write_text("def test_ok():\n    assert True\n")
    return root


def _pytest(root, tmp_path, **extra):
    env = _env(tmp_path, PYTHONPATH=str(REPO / "tests/plugins"), HOME=str(tmp_path / "home"),
               STEADFASTE_PROGRESS_FILE=str(tmp_path / "p.json"), STEADFASTE_PROGRESS_HISTORY=str(tmp_path / "h.json"),
               **extra)
    return subprocess.run([PY, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(root)],
                          env=env, capture_output=True, text=True, timeout=120, cwd=root)


def test_pytest_refuses_when_every_slot_is_held_and_runs_when_free(tmp_path):
    root = _mini_repo(tmp_path)
    h = _holder(tmp_path)
    try:
        busy = _pytest(root, tmp_path)
        assert busy.returncode == 75, busy.stdout + busy.stderr          # known-bad: host busy, tests not run
        assert "host busy" in busy.stdout + busy.stderr
    finally:
        h.kill()
        h.wait()
    free = _pytest(root, tmp_path)
    assert free.returncode == 0, free.stdout + free.stderr
    assert "1 passed" in free.stdout


def test_pytest_without_the_module_says_so_and_still_runs(tmp_path):
    root = _mini_repo(tmp_path, with_lib=False)
    r = _pytest(root, tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "running unguarded" in r.stdout + r.stderr


def test_pytest_under_a_held_marker_takes_no_second_slot(tmp_path):
    root = _mini_repo(tmp_path)
    r = subprocess.run([PY, str(LIB), "run", "--", PY, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(root)],
                       env=_env(tmp_path, PYTHONPATH=str(REPO / "tests/plugins"), HOME=str(tmp_path / "home"),
                                STEADFASTE_PROGRESS_FILE=str(tmp_path / "p.json"),
                                STEADFASTE_PROGRESS_HISTORY=str(tmp_path / "h.json")),
                       capture_output=True, text=True, timeout=120, cwd=root)
    assert r.returncode == 0, r.stdout + r.stderr                      # one slot total, held by the wrapper


# ── consumers + doctor ──────────────────────────────────────────────────────────────────────────────────────────────

def test_dogfood_and_plugin_reference_the_module():
    assert "heavy-slot.py" in (REPO / "ops/scripts/fleet-dogfood.sh").read_text()
    assert "heavy-slot.py" in (REPO / "tests/plugins/fleet_pytest_progress.py").read_text()
    assert (REPO / "tests/plugins/fleet_pytest_progress.py").read_text() == (
        REPO / "skills/software-development/change-test-loop/templates/fleet_pytest_progress.py").read_text()
    assert "lib/heavy-slot.py" in (REPO / "ops/scripts/fleet-update.sh").read_text()


def test_doctor_fails_without_the_module_and_passes_with_it(monkeypatch, tmp_path):
    sys.path.insert(0, str(REPO / "ops/scripts/manage"))
    import fleet_doctor.checks as chk
    from fleet_doctor.results import Results
    monkeypatch.setattr(chk, "HOME", tmp_path)

    def status():
        res = Results()
        chk.check_heavy_slot_guard(res)
        return {c["name"]: c["status"] for c in res.checks}["Heavy-job slot guard"]

    assert status() == "FAIL"
    (tmp_path / ".steadfaste-fleet/scripts/lib").mkdir(parents=True)
    (tmp_path / ".steadfaste-fleet/scripts/lib/heavy-slot.py").write_text("")
    assert status() == "PASS"
