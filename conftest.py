"""Every test run is bounded, whichever interpreter runs it (tests/test_run_limits.py).

- Per test: pytest.ini `timeout`. pytest-timeout enforces it where installed.
  Without the plugin pytest only warned and ran unbounded, so it is enforced
  here with SIGALRM (not on Windows, which has no SIGALRM).
- Whole run: pytest.ini `fleet_run_timeout`, counted from the end of collection (queueing for a host slot does
  not count; collection has the same limit of its own). On expiry the stacks are printed
  and the process exits 124. A thread, not faulthandler.dump_traceback_later:
  pytest cancels that timer on the first failing test.
- Temp trees: a killed run (exit 124, SIGKILL) leaves its `.lock`, and pytest then refuses to delete
  that pytest-N directory for 3 days, so killed runs pile up. A lock whose process is gone is removed
  at start, so the normal retention (pytest.ini) applies and only the newest is kept
  (tests/test_tmp_retention.py).
"""

import faulthandler
import getpass
import os
import pathlib
import signal
import tempfile
import threading

import pytest


def pytest_addoption(parser, pluginmanager):
    parser.addini("fleet_run_timeout", "seconds the whole run may take (0 = no limit)", default="0")
    if not pluginmanager.hasplugin("timeout"):
        parser.addini("timeout", "seconds one test may take (0 = no limit)", default="0")


def _release_dead_run_locks():
    """Unlock pytest-N directories whose run is gone. A live pid (even a reused one) keeps its lock."""
    if os.name != "posix":
        return
    temproot = os.environ.get("PYTEST_DEBUG_TEMPROOT") or tempfile.gettempdir()
    try:
        user = getpass.getuser()
    except (ImportError, KeyError, OSError):
        user = "unknown"  # the name pytest falls back to
    for lock in pathlib.Path(temproot, f"pytest-of-{user}").glob("pytest-*/.lock"):
        try:
            pid = int(lock.read_text())
            if pid > 0:
                os.kill(pid, 0)
        except ProcessLookupError:
            lock.unlink(missing_ok=True)
        except (OSError, ValueError):
            pass


def pytest_configure(config):
    _release_dead_run_locks()
    if not config.pluginmanager.hasplugin("timeout"):
        config.addinivalue_line("markers", "timeout(seconds): limit for this test")
    seconds = float(config.getini("fleet_run_timeout") or 0)
    if seconds <= 0:
        return
    # Output capture swaps fd 2 during tests; keep the terminal's.
    out = os.dup(2)

    def expire():
        os.write(out, f"\n*** test run exceeded {seconds:g}s (fleet_run_timeout) ***\n".encode())
        faulthandler.dump_traceback(file=out, all_threads=True)
        os._exit(124)

    state = {}

    def start():
        if "limit" in state:
            state["limit"].cancel()
        state["limit"] = threading.Timer(seconds, expire)
        state["limit"].daemon = True
        state["limit"].start()

    def pause():
        state["limit"].cancel()

    start()
    config._fleet_run_limit_restart = start
    config._fleet_run_limit_pause = pause
    config.add_cleanup(lambda: state["limit"].cancel())


@pytest.hookimpl(hookwrapper=True)
def pytest_collection_finish(session):
    # The progress plugin queues for a host slot in this hook, for as long as that takes. The limit is on running
    # the tests, so it stops here and starts again once every implementation has returned: time spent queued must
    # never end a run that has not started
    # (tests/test_heavy_slot.py::test_time_spent_queued_does_not_count_against_the_run_limit).
    pause = getattr(session.config, "_fleet_run_limit_pause", None)
    restart = getattr(session.config, "_fleet_run_limit_restart", None)
    if pause:
        pause()
    try:
        yield
    finally:
        if restart:
            restart()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item):
    seconds = 0.0
    if not item.config.pluginmanager.hasplugin("timeout") and hasattr(signal, "SIGALRM") \
            and threading.current_thread() is threading.main_thread():
        marker = item.get_closest_marker("timeout")
        if marker and (marker.args or "timeout" in marker.kwargs):
            seconds = float(marker.args[0] if marker.args else marker.kwargs["timeout"])
        else:
            seconds = float(item.config.getini("timeout") or 0)
    if seconds <= 0:
        yield
        return

    def expire(signum, frame):
        pytest.fail(f"Timeout: test exceeded {seconds:g}s")

    previous = signal.signal(signal.SIGALRM, expire)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
