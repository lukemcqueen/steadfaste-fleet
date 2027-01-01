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

Two runs in one checkout do not overwrite each other: each also writes <status file stem>.<pid>.json while it runs (the
unsuffixed file is whichever run wrote last), and the durations history is merged under a lock and replaced atomically.

Host lanes (ops/scripts/lib/heavy-slot.py): once the tests are collected the run takes a host slot, in the quick lane when
the selected tests are estimated at 120 s or less (recorded durations; a test without one counts as the 95th percentile
of the recorded tests), else the long lane. A worktree without its own history reads the main checkout's. It queues with no time limit,
prints where it stands and always runs. `--fleet-lane=long` forces the long lane.
"""
from __future__ import annotations

import faulthandler
import fcntl
import hashlib
import json
import os
import shlex
import resource
import signal
import statistics
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

KST = ZoneInfo("Asia/Seoul")
# pytest's fd-level capture redirects fd 2 for the duration of every test, so a heartbeat printed to sys.__stderr__ is
# swallowed exactly while a slow test runs (found 2026-12-17: ticks only appeared between tests). Duplicate the REAL stderr
# fd at import time, which happens at -p processing, before capture starts, and write to the duplicate.
try:
    _OUT = os.fdopen(os.dup(2), "w", buffering=1)
    _REAL_FDS = [os.dup(fd) for fd in (0, 1, 2)]   # for a restart after a bump: pytest points 0-2 at capture files
except OSError:  # pragma: no cover - no usable fd 2
    _OUT = sys.__stderr__
    _REAL_FDS = []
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


MAX_LOAD_FRACTION = _env_float("STEADFASTE_MAX_LOAD_FRACTION", 1.6)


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


QUICK_SECONDS = 120            # a selection estimated at or under this takes the quick lane
UNKNOWN_FLOOR_SECONDS = 1.0    # a test without a recorded duration counts as the history's 95th percentile, at least this
UNKNOWN_NO_HISTORY_SECONDS = 2.0  # ...and as this when there is no history at all (60 new tests still fit the quick lane)
CAP_MEMORY_SECONDS = 24 * 3600  # how long a selection that hit the quick cap goes straight to the long lane


def selection_key(ids) -> str:
    return hashlib.sha1("\n".join(sorted(ids)).encode()).hexdigest()[:16]


def unknown_seconds(history) -> float:
    """What one test without a recorded duration is counted as: the 95th percentile of the recorded tests."""
    if not history:
        return UNKNOWN_NO_HISTORY_SECONDS
    values = sorted(history.values())
    return max(UNKNOWN_FLOOR_SECONDS, values[min(len(values) - 1, int(len(values) * 0.95))])


def choose_lane(ids, history, forced=None, capped_recently=False):
    """(lane, reason). Quick when the estimate fits. A test without a recorded duration is counted high (its file's
    median, else the 95th percentile of all recorded tests), so a NEW test file still runs in the quick lane instead
    of queueing behind full suites; a wrong guess costs at most the quick cap, after which the selection runs long."""
    if forced == "long":
        return "long", "--fleet-lane=long"
    if capped_recently:
        return "long", "this selection hit the quick lane's cap in the last 24 h"
    by_file: dict = {}
    for nodeid, seconds in history.items():
        by_file.setdefault(nodeid.split("::")[0], []).append(seconds)
    guess = unknown_seconds(history)
    unknown = sum(1 for i in ids if i not in history)
    est = sum(history[i] if i in history
              else statistics.median(by_file[i.split("::")[0]]) if i.split("::")[0] in by_file else guess for i in ids)
    note = f", {unknown} of {len(ids)} tests without a recorded duration" if unknown else ""
    return ("quick" if est <= QUICK_SECONDS else "long"), f"estimated {fmt_duration(est)}{note}"


def default_history_file(root: Path) -> Path:
    """<root>/.pytest_durations.json; a linked git worktree without one uses the main checkout's (the file is
    git-ignored, so a fresh worktree has none and every run there would look unmeasured)."""
    own = root.joinpath(".pytest_durations.json")
    if own.exists():
        return own
    try:
        dotgit = root.joinpath(".git")
        if dotgit.is_file():
            gitdir = Path(dotgit.read_text().split("gitdir:", 1)[1].strip())
            if gitdir.parent.name == "worktrees":
                main = gitdir.parent.parent.parent.joinpath(".pytest_durations.json")
                if main.exists():
                    return main
    except (OSError, IndexError):
        pass
    return own


def merge_durations(path: Path, new: dict, fallback: dict) -> None:
    """Add this run's durations to the history under a lock, replacing the file atomically, so two runs finishing
    together both keep their numbers and a reader never sees half a file."""
    with open(path.with_name(path.name + ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            loaded = json.loads(path.read_text())
            current = {k: float(v) for k, v in loaded.items()} if isinstance(loaded, dict) else dict(fallback)
        except Exception:
            current = dict(fallback)
        current.update(new)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps({k: round(v, 3) for k, v in current.items()}))
        os.replace(tmp, path)


class ProgressPlugin:
    def __init__(self, rootdir: Path, config=None):
        self.root = Path(rootdir)
        self.config = config
        self.status_file = Path(os.environ.get("STEADFASTE_PROGRESS_FILE", self.root / ".pytest_progress.json"))
        self.history_file = Path(os.environ.get("STEADFASTE_PROGRESS_HISTORY") or default_history_file(self.root))
        self.run_file = self.status_file.with_suffix(f".{os.getpid()}.json")    # this run's own copy
        self.caps_file = self.history_file.with_suffix(".caps.json")            # selections that hit the quick cap
        self.history: dict = {}
        self.durations: dict = {}
        self.all_ids: list = []
        self.parallel = False                  # True once a pytest-xdist worker has reported its collection
        self.finished: set = set()
        self.passed_files: set[str] = set()
        self.counts = {"pass": 0, "fail": 0, "skip": 0}
        self.current = None
        self.current_started = 0.0
        self.started = time.time()
        self.stop = threading.Event()
        self.lock = threading.Lock()
        # One line and one file write at a time. The ticker and the main thread share a pid, hence a temp file name:
        # written together, the status file came out as two JSON texts run into each other (2026-12-28). Always taken
        # before self.lock.
        self.emit_lock = threading.Lock()
        # Test receipt (ops/scripts/lib/test-receipt-check.py): what this run tested, read by the commit, close and
        # push gates so that they run no tests themselves. The tree is read here, before collection imports anything.
        self.receipts = None
        self.tree_before = None
        self.partial_files: set = set()        # files with a deselected test: they never count as run
        if config is not None and not os.environ.get(RECEIPT_OFF_ENV) and not hasattr(config, "workerinput"):
            try:
                self.receipts = _load_lib(self.root, "test-receipt-check.py", "steadfaste_test_receipts")
                self.tree_before = self.receipts.snapshot(self.root) if self.receipts else None
            except Exception:
                self.receipts = self.tree_before = None      # not a git checkout, or git failed: no receipt

    def pytest_deselected(self, items):
        self.partial_files.update(i.nodeid.split("::", 1)[0] for i in items)

    def _write_receipt(self, exitstatus):
        """One receipt per run that executed tests. Never raises: a run is not failed by its own record."""
        if self.receipts is None or self.tree_before is None or not self.finished:
            return
        try:
            args = [str(a) for a in self.config.invocation_params.args]
            # What the caller added: the command line and PYTEST_ADDOPTS. The ini file's own addopts are the
            # configured suite, not a narrowing of it.
            try:
                asked = args + shlex.split(os.environ.get("PYTEST_ADDOPTS", ""))
            except ValueError:
                asked = args + ["-k"]                # unreadable options: never a full run
            narrowing = sorted({NARROWING[a.split("=", 1)[0]] for a in asked if a.split("=", 1)[0] in NARROWING}
                               | {"-k" for a in asked if a.startswith("-k") and a != "-k"}
                               | {"-m" for a in asked if a.startswith("-m") and a != "-m"}
                               | {"-c" for a in asked if a.startswith("-c") and not a.startswith("--") and a != "-c"}
                               | {"-o" for a in asked if a.startswith("-o") and not a.startswith("--") and a != "-o"}
                               | {"node id" for a in asked if "::" in a and not a.startswith("-")})
            picked = {a.split("::", 1)[0] for a in args if "::" in a and not a.startswith("-")}
            by_file: dict = {}
            for nodeid in self.all_ids:
                by_file.setdefault(nodeid.split("::", 1)[0], []).append(nodeid)
            top = Path(self.receipts._git(self.root, "rev-parse", "--show-toplevel").strip())
            prefix = self.root.resolve().relative_to(top.resolve()).as_posix()
            rel = (lambda f: f) if prefix == "." else (lambda f: f"{prefix}/{f}")
            partial = {f for f in by_file if f in self.partial_files
                       or any(f == q or f.endswith("/" + q) or q.endswith("/" + f) for q in picked)
                       or any(i not in self.finished for i in by_file[f])}
            # --lf and --sw drop tests that passed last time while COLLECTING, with no deselect report, so the
            # plugin cannot tell which files lost tests: under them no file counts as run fully. Read from the
            # parsed options, which also sees them in the ini file's addopts.
            rerun = [name for name, opt in (("--lf", "lf"), ("--sw", "stepwise"), ("--sw", "stepwise_skip"))
                     if self.config.getoption(opt, False)]
            # In a parallel run the workers deselect, and this process hears nothing of it: the same rule.
            if self.parallel:
                rerun += [name for name, opt in (("-k", "keyword"), ("-m", "markexpr"), ("--deselect", "deselect"))
                          if self.config.getoption(opt, None)]
            if rerun:
                partial = set(by_file)
                narrowing = sorted(set(narrowing) | set(rerun))
            # A FULL run: the whole configured suite, nothing narrowed, nothing left out. Decided from what ran,
            # not from what the caller says it is. pytest itself says where its file arguments came from: only
            # a run started in the root directory with none given (so the configured testpaths, or the root)
            # is the suite. A run from a subdirectory collects that subdirectory.
            source = getattr(getattr(self.config, "args_source", None), "name", None)
            started_in = Path(str(self.config.invocation_params.dir)).resolve()
            positional = source == "ARGS" or started_in != self.root.resolve()
            if source is None and not narrowing and not positional:
                try:
                    positional = any((d / a.split("::", 1)[0]).exists()
                                     for a in asked if not a.startswith("-")
                                     for d in (self.root, started_in))
                except OSError:
                    positional = True  # Unknown input cannot count as a whole suite.
            full = not narrowing and not positional and not partial and not self.partial_files
            path = self.receipts.write_receipt(top, self.tree_before, self.receipts.snapshot(self.root), {
                "kind": "full" if full else "targeted", "declared_kind": os.environ.get("FLEET_TEST_KIND"),
                "files_run_fully": sorted(rel(f) for f in by_file if f not in partial),
                "files_partial": sorted(rel(f) for f in partial), "counts": dict(self.counts),
                "files_passed": sorted(rel(f) for f in self.passed_files),
                "exit_status": int(exitstatus), "narrowing": narrowing, "args": args,
                "started": round(self.started), "finished": round(time.time())})
            _say(f"[test-receipt] {path}")
        except Exception as exc:
            _say(f"[test-receipt] not written: {exc}")

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(self, node, ids):
        """A pytest-xdist controller collects nothing itself: every worker reports the same list, the first counts.
        Without it the receipt of a parallel run covered no file and the progress line had no total."""
        if not self.parallel:
            self.parallel = True
            self.all_ids = list(ids)
            self._load_history()
            self._prune_run_files()
            self._emit(note="collected")
            threading.Thread(target=self._loop, daemon=True).start()

    def pytest_collection_finish(self, session):
        self.all_ids = [i.nodeid for i in session.items]
        self._load_history()
        self._prune_run_files()
        if self.config is not None and self.all_ids and not self.config.getoption("collectonly", False):
            _heavy_slot_guard(self.config, self)   # queues here for as long as it takes; the clock starts after
        self.started = time.time()
        self._emit(note="collected")
        threading.Thread(target=self._loop, daemon=True).start()

    def _load_history(self):
        try:
            loaded = json.loads(self.history_file.read_text())
            # Only a {test id: seconds} mapping is history; null, a list or non-numbers are not.
            self.history = ({k: float(v) for k, v in loaded.items()} if isinstance(loaded, dict) else {})
        except Exception:
            self.history = {}

    def _prune_run_files(self):
        """Per-run status files of runs that were killed: nobody else removes them."""
        try:
            for f in self.status_file.parent.glob(self.status_file.stem + ".*.json"):
                pid = f.name[len(self.status_file.stem) + 1:-len(".json")]
                if pid.isdigit():
                    try:
                        os.kill(int(pid), 0)
                    except ProcessLookupError:
                        f.unlink(missing_ok=True)
                    except OSError:
                        pass
        except OSError:
            pass

    def capped_recently(self) -> bool:
        try:
            return time.time() - float(json.loads(self.caps_file.read_text()).get(selection_key(self.all_ids), 0)) \
                < CAP_MEMORY_SECONDS
        except Exception:
            return False

    def record_cap(self):
        """The quick lane stopped this selection: remember it so the rerun goes to the long lane by itself."""
        try:
            try:
                caps = json.loads(self.caps_file.read_text())
            except Exception:
                caps = {}
            now = time.time()
            caps = {k: v for k, v in caps.items() if now - float(v) < CAP_MEMORY_SECONDS} if isinstance(caps, dict) else {}
            caps[selection_key(self.all_ids)] = round(now)
            tmp = self.caps_file.with_name(f"{self.caps_file.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(caps))
            os.replace(tmp, self.caps_file)
        except Exception:
            pass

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
                if key == "pass":
                    self.passed_files.add(report.nodeid.split("::", 1)[0])
            elif report.when == "teardown" and report.failed:
                self.counts["fail"] += 1

    def pytest_sessionfinish(self, session, exitstatus):
        self.stop.set()
        self._emit(note="finished")
        try:
            self.run_file.unlink(missing_ok=True)
        except OSError:
            pass
        if _HEAVY_SLOT is not None:
            _HEAVY_SLOT.release()
        self._write_receipt(exitstatus)
        if not self.durations:  # collect-only / nothing ran: leave the last real history alone
            return
        try:
            merge_durations(self.history_file, self.durations, self.history)
        except Exception:
            pass

    def _loop(self):
        while not self.stop.wait(INTERVAL):
            self._tick()

    def _tick(self):
        """A periodic line, unless the run has finished meanwhile: "finished" is the last thing written."""
        with self.emit_lock:
            if not self.stop.is_set():
                self._write_status()

    def _emit(self, note=""):
        with self.emit_lock:
            self._write_status(note)

    def _write_status(self, note=""):
        """Callers hold emit_lock."""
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
        for target in (self.status_file,) + (() if note == "finished" else (self.run_file,)):
            try:
                tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
                tmp.write_text(json.dumps(state, indent=1))
                os.replace(tmp, target)
            except Exception:
                pass


ACTIVE_ENV = "STEADFASTE_PROGRESS_ACTIVE"


# ── host-wide heavy-job lanes (operator 2026-12-18: do not saturate the shared dev host; 2026-12-24: never give up) ──
# One slot per pytest controller, taken after collection so the lane fits the selection; docs in
# ops/scripts/lib/heavy-slot.py. The slot object is kept in a module global because closing its fd would release the
# slot while tests still run. Waiting has no time limit and never exits 75.
_HEAVY_SLOT = None
_START_CWD = os.getcwd()
_START_ENV = dict(os.environ)      # a run restarted after a bump gets this, not what a test patched
_REQUEUE_KEYS = ("STEADFASTE_HEAVY_PRIORITY", "STEADFASTE_HEAVY_BUMPED")   # set by the slot module on a bump
GUARD_OFF_ENV = "STEADFASTE_HEAVY_SLOT_OFF"  # tests of the plugin itself; never set it in a real run


RECEIPT_OFF_ENV = "STEADFASTE_TEST_RECEIPT_OFF"   # tests of the plugin itself; a run without a receipt gates nothing
# Options after which a file's tests may not all have run. A file a narrowed run did finish still counts (except
# under --lf and --sw, where no file does); the receipt lists the flags so a reader sees how the run was shaped.
NARROWING = {"-k": "-k", "-m": "-m", "--deselect": "--deselect", "--lf": "--lf", "--last-failed": "--lf",
             "-x": "-x", "--exitfirst": "-x", "--maxfail": "--maxfail", "--sw": "--sw", "--stepwise": "--sw",
             "--sw-skip": "--sw", "--stepwise-skip": "--sw",
             # files the run never collects, and options that swap the configured suite for another one
             "--ignore": "--ignore", "--ignore-glob": "--ignore", "--pyargs": "--pyargs",
             "-c": "-c", "--config-file": "-c", "--rootdir": "--rootdir", "--confcutdir": "--confcutdir",
             "-o": "-o", "--override-ini": "-o"}


def _load_lib(rootpath: Path, name: str, module: str):
    import importlib.util
    for cand in (rootpath / "ops" / "scripts" / "lib" / name,
                 Path.home() / ".steadfaste-fleet" / "scripts" / "lib" / name):
        if cand.is_file():
            spec = importlib.util.spec_from_file_location(module, cand)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
    return None


def _load_heavy_slot(rootpath: Path):
    return _load_lib(rootpath, "heavy-slot.py", "steadfaste_heavy_slot")


def _say(message: str) -> None:
    try:
        print(message, file=_OUT, flush=True)
    except Exception:
        pass


def _restart_after_bump() -> None:
    """A top-priority job took this run's slot: start the same pytest command again; it queues at the front."""
    _say("[heavy-slot] restarting this pytest run from the start; it will queue at the front and run by itself.")
    # This runs in the middle of a test, with no teardown. The rerun must start as the first run did:
    # - the environment of the start, not what the interrupted test patched (a patched slot directory or guard
    #   switch would let the rerun skip the host limit), plus the two variables that put it at the front once;
    # - no pending alarm: a per-test SIGALRM timer survives exec while its handler does not, and would kill the
    #   rerun while it waits in the queue.
    env = dict(_START_ENV)
    for key in _REQUEUE_KEYS:
        if key in os.environ:
            env[key] = os.environ[key]
    try:
        signal.setitimer(signal.ITIMER_REAL, 0)
    except (AttributeError, OSError, ValueError):
        pass
    try:
        os.chdir(_START_CWD)
        for fd, real in enumerate(_REAL_FDS):
            os.dup2(real, fd)
    except OSError:
        pass
    os.execve(sys.executable, [sys.executable] + sys.orig_argv[1:], env)


def is_parallel_controller(config) -> bool:
    """True for the controller of a pytest-xdist run (`-n N` or `--dist ...`), False for its workers and plain runs."""
    if hasattr(config, "workerinput"):
        return False
    option = getattr(config, "option", None)
    return bool(getattr(option, "numprocesses", None)) or getattr(option, "dist", "no") not in ("no", None)


def _heavy_slot_guard(config, plugin, parallel=False) -> None:
    global _HEAVY_SLOT
    # A parallel run's workers take no slot: the controller holds one long-lane slot for the whole run (below).
    if os.environ.get(GUARD_OFF_ENV) or hasattr(config, "workerinput") or _HEAVY_SLOT is not None:
        return
    try:
        hs = _load_heavy_slot(config.rootpath)
    except Exception as exc:  # a broken guard must not take the test run down; the doctor flags the host
        _say(f"[heavy-slot] guard failed to load ({exc!r}); running unguarded")
        return
    if hs is None:
        _say("[heavy-slot] guard unavailable (heavy-slot.py not found); running unguarded")
        return
    if not hasattr(hs, "LANES"):   # a module from before the lanes: its API differs and it gives up after a wait
        _say("[heavy-slot] the slot module found is older than this plugin (no lanes; run fleet-update); "
             "running unguarded")
        return
    if not hs.held_by_parent():
        if parallel:
            lane, why = "long", "pytest-xdist: one slot for the controller, taken before its workers start"
        else:
            lane, why = choose_lane(plugin.all_ids, plugin.history, config.getoption("fleet_lane", None),
                                    plugin.capped_recently())

        def on_cap():
            if lane == "quick":
                plugin.record_cap()
            try:
                faulthandler.dump_traceback(file=_OUT, all_threads=True)   # where it was when the cap hit
            except Exception:
                pass

        slot = hs.HeavySlot(f"pytest:{config.rootpath.name}", lane, on_cap=on_cap, on_bump=_restart_after_bump,
                            priority=hs.env_priority())
        if _REAL_FDS:
            slot.out_fd = _REAL_FDS[2]   # its cap and bump notices go to the real stderr, not pytest's capture file
        what = "parallel run" if parallel else f"{len(plugin.all_ids)} tests"
        _say(f"[heavy-slot] {what}, {lane} lane ({why})")
        slot.acquire(say=_say)
        _HEAVY_SLOT = slot
        os.environ[hs.MARK] = slot.marker()
        for key in _REQUEUE_KEYS:               # they belong to this run, not to what its tests start
            os.environ.pop(key, None)
    try:
        os.nice(10)  # be a good neighbour on a shared host
    except OSError:
        pass
    # A pytest-xdist run (ci-run-tests.sh uses it on the CI box) holds ONE long-lane slot
    # whatever its worker count (pytest_configure below); charging a slot per worker is not done.


def pytest_addoption(parser):
    parser.addoption("--fleet-lane", choices=("long",), default=None,
                     help="take a long-lane host slot even when the selection looks quick")


def pytest_configure(config):
    # A pytest run started BY a test of this suite (many tests drive a child pytest in the repo) inherits this variable.
    # It must not overwrite the outer run's status file and durations history, nor interleave its own ticks, so it stays quiet.
    if os.environ.get(ACTIVE_ENV):
        return
    os.environ[ACTIVE_ENV] = "1"
    plugin = ProgressPlugin(config.rootpath, config)
    config.pluginmanager.register(plugin, "steadfaste-progress")
    if is_parallel_controller(config) and not config.getoption("collectonly", False):
        # A pytest-xdist controller answers pytest_collection itself, so pytest_collection_finish never fires in it
        # and the slot would never be taken. It queues here instead, before the workers start, in the long lane
        # (nothing is collected yet to estimate from). The run limit of conftest.py does not count the queue time
        # (tests/test_heavy_slot.py::test_a_parallel_run_whose_controller_never_collects_still_takes_one_long_slot).
        pause = getattr(config, "_fleet_run_limit_pause", None)
        restart = getattr(config, "_fleet_run_limit_restart", None)
        if pause:
            pause()
        try:
            _heavy_slot_guard(config, plugin, parallel=True)
        finally:
            if restart:
                restart()
