"""pytest plugin: a once-a-minute progress line, so nobody waits on a test run in the dark.

Load with `-p fleet_pytest_progress` (pytest.ini `addopts` does, with `pythonpath = tests/plugins`, so a bare `pytest` has it and PYTHONPATH stays unset). Env: STEADFASTE_PROGRESS_FILE / STEADFASTE_PROGRESS_HISTORY relocate the two files; a pytest run nested inside a test (STEADFASTE_PROGRESS_ACTIVE
set by the outer run) stays silent and writes nothing. Every
STEADFASTE_PROGRESS_INTERVAL seconds (default 60) it prints, to the real stderr, one line:

    [progress 13:10:02 KST] 1234/5400 22.9% | pass 1200 fail 3 skip 31 | 12m10s elapsed, ETA ~35m (history) |
    running tests/test_x.py::test_y 95s | slowest so far tests/test_z.py::test_w 210s

and rewrites STEADFASTE_PROGRESS_FILE (default <rootdir>/.pytest_progress.json) with the same numbers, so a monitor can
read them without parsing logs. ETA comes from per-test durations of the PREVIOUS run (`.pytest_durations.json`, git-ignored,
rewritten at the end of every run, failures included); a test with no history counts as the median. With no history the ETA is
the plain rate and says so. The line always names the test that is running and for how long, which is what tells a slow test
from a hang (pytest-timeout bounds each test, `timeout` in pytest.ini).
"""
from __future__ import annotations

import json
import os
import resource
import statistics
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
# pytest's fd-level capture redirects fd 2 for the duration of every test, so a heartbeat printed to sys.__stderr__ is
# swallowed exactly while a slow test runs (found 2026-12-17: ticks only appeared between tests). Duplicate the REAL stderr
# fd at import time, which happens at -p processing, before capture starts, and write to the duplicate.
try:
    _OUT = os.fdopen(os.dup(2), "w", buffering=1)
except OSError:  # pragma: no cover - no usable fd 2
    _OUT = sys.__stderr__
def _env_float(name, default):
    """A malformed value falls back to the default: a progress heartbeat must never break the run."""
    try:
        value = float(os.environ.get(name, default))
    except ValueError:
        return float(default)
    return value if value > 0 else float(default)


INTERVAL = _env_float("STEADFASTE_PROGRESS_INTERVAL", 60)


def fmt_duration(seconds: float) -> str:
    seconds = int(max(0, seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h{m:02d}m" if h else (f"{m}m{s:02d}s" if m else f"{s}s")


MAX_LOAD_FRACTION = _env_float("STEADFASTE_MAX_LOAD_FRACTION", 0.9)


def resource_note(load1: float, cpus: int, rss_mb: float):
    """(text, saturated). The host is saturated when the 1-minute load is above MAX_LOAD_FRACTION of the CPUs: a test
    run must leave the machine usable, so the tick says so instead of letting a pegged host look like a slow suite."""
    cpus = max(1, cpus)
    saturated = load1 / cpus > MAX_LOAD_FRACTION
    return f"load {load1:.1f}/{cpus}cpu rss {rss_mb:.0f}MB" + (" HOST SATURATED" if saturated else ""), saturated


def _sample_resources():
    try:
        load1 = os.getloadavg()[0]
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        rss_mb = rss / (1024 * 1024) if sys.platform == "darwin" else rss / 1024  # bytes on macOS, KB on Linux
        return load1, os.cpu_count() or 1, rss_mb
    except (OSError, AttributeError):
        return None


def estimate_remaining(remaining_ids, history, done, elapsed, all_ids=None):
    """Return (seconds, basis). History sums known durations (median for unknown tests) but ONLY when it covers at least
    80 percent of the tests in this run (a history from a partial run would call the rest instant); else the plain rate."""
    covered = 1.0 if all_ids is None else (sum(1 for i in all_ids if i in history) / len(all_ids) if all_ids else 0.0)
    if history and covered >= 0.8:
        median = statistics.median(history.values())
        return sum(history.get(i, median) for i in remaining_ids), "history"
    if done:
        return elapsed / done * len(remaining_ids), "rate, no history"
    return None, "no data yet"


class ProgressPlugin:
    def __init__(self, rootdir: Path):
        self.root = Path(rootdir)
        self.status_file = Path(os.environ.get("STEADFASTE_PROGRESS_FILE", self.root / ".pytest_progress.json"))
        self.history_file = Path(os.environ.get("STEADFASTE_PROGRESS_HISTORY", self.root / ".pytest_durations.json"))
        self.history: dict = {}
        self.durations: dict = {}
        self.all_ids: list = []
        self.finished: set = set()
        self.counts = {"pass": 0, "fail": 0, "skip": 0}
        self.current = None
        self.current_started = 0.0
        self.started = time.time()
        self.stop = threading.Event()
        self.lock = threading.Lock()

    def pytest_collection_finish(self, session):
        self.all_ids = [i.nodeid for i in session.items]
        try:
            loaded = json.loads(self.history_file.read_text())
            # Only a {test id: seconds} mapping is history; null, a list or non-numbers are not.
            self.history = ({k: float(v) for k, v in loaded.items()} if isinstance(loaded, dict) else {})
        except Exception:
            self.history = {}
        self.started = time.time()
        self._emit(note="collected")
        threading.Thread(target=self._loop, daemon=True).start()

    def pytest_runtest_logstart(self, nodeid, location):
        with self.lock:
            self.current, self.current_started = nodeid, time.time()

    def pytest_runtest_logreport(self, report):
        with self.lock:
            if report.when == "call" or (report.when == "setup" and not report.passed):
                self.durations[report.nodeid] = self.durations.get(report.nodeid, 0.0) + report.duration
                self.finished.add(report.nodeid)
                key = "fail" if report.failed else "skip" if report.skipped else "pass"
                self.counts[key] += 1
            elif report.when == "teardown" and report.failed:
                self.counts["fail"] += 1

    def pytest_sessionfinish(self, session, exitstatus):
        self.stop.set()
        self._emit(note="finished")
        if not self.durations:  # collect-only / nothing ran: leave the last real history alone
            return
        try:
            merged = {**self.history, **self.durations}
            self.history_file.write_text(json.dumps({k: round(v, 3) for k, v in merged.items()}))
        except Exception:
            pass

    def _loop(self):
        while not self.stop.wait(INTERVAL):
            self._emit()

    def _emit(self, note=""):
        with self.lock:
            total, done = len(self.all_ids), len(self.finished)
            elapsed = time.time() - self.started
            remaining = [i for i in self.all_ids if i not in self.finished]
            secs, basis = estimate_remaining(remaining, self.history, done, elapsed, self.all_ids)
            running = (self.current, time.time() - self.current_started) if self.current and self.current not in self.finished else None
            slowest = max(self.durations.items(), key=lambda kv: kv[1], default=None)
            pct = 100.0 * done / total if total else 0.0
            state = {"updated_kst": datetime.now(KST).isoformat(timespec="seconds"), "total": total, "done": done,
                     "percent": round(pct, 1), **self.counts, "elapsed_seconds": round(elapsed),
                     "eta_seconds": None if secs is None else round(secs), "eta_basis": basis,
                     "running": running[0] if running else None,
                     "running_seconds": round(running[1]) if running else None,
                     "slowest": [slowest[0], round(slowest[1], 1)] if slowest else None, "note": note}
            res = _sample_resources()
            res_text, saturated = resource_note(*res) if res else ("", False)
            state.update(resources=res_text, host_saturated=saturated)
        parts = [f"[progress {datetime.now(KST):%H:%M:%S} KST] {done}/{total} {pct:.1f}%",
                 f"pass {self.counts['pass']} fail {self.counts['fail']} skip {self.counts['skip']}",
                 f"{fmt_duration(elapsed)} elapsed" + (f", ETA ~{fmt_duration(secs)} ({basis})" if secs is not None else f", ETA unknown ({basis})")]
        if running:
            parts.append(f"running {running[0]} {fmt_duration(running[1])}")
        if slowest:
            parts.append(f"slowest {slowest[0]} {fmt_duration(slowest[1])}")
        if res_text:
            parts.append(res_text)
        if note:
            parts.append(note)
        # Independent guards: a dead stderr dup must not leave the status file stale (a monitor would read old numbers as live).
        try:
            print(" | ".join(parts), file=_OUT, flush=True)
        except Exception:
            pass
        try:
            self.status_file.write_text(json.dumps(state, indent=1))
        except Exception:
            pass


ACTIVE_ENV = "STEADFASTE_PROGRESS_ACTIVE"


# ── host-wide heavy-job slot (operator 2026-12-18: do not saturate the shared dev host) ─────────────────────────────
# One slot per pytest controller; docs in ops/scripts/lib/heavy-slot.py. The slot object is kept in a module global
# because closing its fd would release the slot while tests still run. A busy host exits 75, which is not a test failure.
_HEAVY_SLOT = None
GUARD_OFF_ENV = "STEADFASTE_HEAVY_SLOT_OFF"  # tests of the plugin itself; never set it in a real run


def _load_heavy_slot(rootpath: Path):
    import importlib.util
    for cand in (rootpath / "ops" / "scripts" / "lib" / "heavy-slot.py",
                 Path.home() / ".steadfaste-fleet" / "scripts" / "lib" / "heavy-slot.py"):
        if cand.is_file():
            spec = importlib.util.spec_from_file_location("steadfaste_heavy_slot", cand)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    return None


def _heavy_slot_guard(config) -> None:
    global _HEAVY_SLOT
    if os.environ.get(GUARD_OFF_ENV) or hasattr(config, "workerinput"):  # xdist workers ride the controller's slot
        return
    try:
        hs = _load_heavy_slot(config.rootpath)
    except Exception as exc:  # a broken guard must not take the test run down; the doctor flags the host
        print(f"[heavy-slot] guard failed to load ({exc!r}); running unguarded", file=_OUT)
        return
    if hs is None:
        print("[heavy-slot] guard unavailable (heavy-slot.py not found); running unguarded", file=_OUT)
        return
    if not hs.held_by_parent():
        slot = hs.HeavySlot(f"pytest:{config.rootpath.name}")
        if not slot.acquire(say=lambda m: print(m, file=_OUT)):
            import pytest
            pytest.exit(f"[heavy-slot] {hs.BUSY_MSG}", returncode=hs.EX_TEMPFAIL)
        _HEAVY_SLOT = slot
        os.environ[hs.MARK] = slot.marker()
    try:
        os.nice(10)  # be a good neighbour on a shared host
    except OSError:
        pass
    n = getattr(config.option, "numprocesses", None)  # pytest-xdist, when installed: a slot is not a licence for -n auto
    if n:
        cap = hs.clamp_workers(n, os.cpu_count() or 1, hs.n_slots())
        if str(n) in ("auto", "logical") or int(n) > cap:
            config.option.numprocesses = cap


def pytest_configure(config):
    # A pytest run started BY a test of this suite (many tests drive a child pytest in the repo) inherits this variable.
    # It must not overwrite the outer run's status file and durations history, nor interleave its own ticks, so it stays quiet.
    if os.environ.get(ACTIVE_ENV):
        return
    os.environ[ACTIVE_ENV] = "1"
    _heavy_slot_guard(config)
    config.pluginmanager.register(ProgressPlugin(config.rootpath), "steadfaste-progress")
