"""Every test run is bounded, whichever interpreter runs it (tests/test_run_limits.py).

- Per test: pytest.ini `timeout`. pytest-timeout enforces it where installed.
  Without the plugin pytest only warned and ran unbounded, so it is enforced
  here with SIGALRM (not on Windows, which has no SIGALRM).
- Whole run: pytest.ini `fleet_run_timeout`. On expiry the stacks are printed
  and the process exits 124. A thread, not faulthandler.dump_traceback_later:
  pytest cancels that timer on the first failing test.
"""

import faulthandler
import os
import signal
import threading

import pytest


def pytest_addoption(parser, pluginmanager):
    parser.addini("fleet_run_timeout", "seconds the whole run may take (0 = no limit)", default="0")
    if not pluginmanager.hasplugin("timeout"):
        parser.addini("timeout", "seconds one test may take (0 = no limit)", default="0")


def pytest_configure(config):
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

    limit = threading.Timer(seconds, expire)
    limit.daemon = True
    limit.start()
    config.add_cleanup(limit.cancel)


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
