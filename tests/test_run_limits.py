"""A test run is always bounded, whichever interpreter runs it.

pytest.ini's `timeout` belongs to pytest-timeout. An interpreter without that
plugin ignored it and ran with no limit at all (2026-12-11). The root
conftest.py enforces it then, and caps the whole run on every interpreter.
"""

import configparser
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="per-test fallback needs SIGALRM")

HANG = """
import time

def test_hangs():
    time.sleep(8)

def test_after():
    pass
"""


def run(tmp_path, body, ini="", plugin=False, conftest=True, args=()):
    """pytest over one throwaway file, set up like the repo root."""
    tmp_path.mkdir(exist_ok=True)
    (tmp_path / "pytest.ini").write_text("[pytest]\n" + ini)
    if conftest:
        shutil.copy(REPO / "conftest.py", tmp_path / "conftest.py")
    (tmp_path / "test_sample.py").write_text(body)
    argv = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-rf", *args]
    if not plugin:
        argv += ["-p", "no:timeout"]
    start = time.monotonic()
    done = subprocess.run(argv, cwd=tmp_path, capture_output=True, text=True, timeout=90)
    return done.returncode, done.stdout + done.stderr, time.monotonic() - start


@POSIX_ONLY
def test_a_hang_fails_that_test_without_the_plugin(tmp_path):
    rc, out, _ = run(tmp_path, HANG, ini="timeout = 1\n")
    assert rc == 1, out
    assert "exceeded 1s" in out
    assert "1 failed, 1 passed" in out


def test_without_the_conftest_the_same_hang_passes(tmp_path):
    """Negative control: the failure above comes from the conftest."""
    rc, out, _ = run(tmp_path, HANG.replace("8", "2"), ini="timeout = 1\n", conftest=False)
    assert rc == 0, out


@POSIX_ONLY
def test_a_test_can_ask_for_longer(tmp_path):
    body = """
import time, pytest

@pytest.mark.timeout(20)
def test_slow():
    time.sleep(2)
"""
    rc, out, _ = run(tmp_path, body, ini="timeout = 1\n")
    assert rc == 0, out


def test_the_plugin_still_does_it_where_installed(tmp_path):
    pytest.importorskip("pytest_timeout")
    rc, out, _ = run(tmp_path, HANG, ini="timeout = 1\n", plugin=True)
    assert rc != 0 and "Timeout" in out, out


def test_the_whole_run_is_capped_even_after_a_failure(tmp_path):
    body = ("import time\n\ndef test_fails():\n    assert False\n\n"
            "def test_hangs():\n    time.sleep(60)\n")
    rc, out, took = run(tmp_path, body, ini="fleet_run_timeout = 3\n")
    assert rc == 124, out
    assert "test run exceeded 3s" in out
    assert "test_hangs" in out  # the stack says where it was
    assert took < 30


def test_a_parallel_run_is_capped_too(tmp_path):
    """The CI box runs the full suite on pytest-xdist workers (ci-run-tests.sh); the limit still ends the whole run."""
    pytest.importorskip("xdist")
    parallel = ("-n", "2", "--dist", "loadfile")
    body = "import time\n\ndef test_hangs():\n    time.sleep(%d)\n"
    rc, out, _ = run(tmp_path / "capped", body % 60, ini="fleet_run_timeout = 5\n", args=parallel)
    assert rc == 124, out
    assert "test run exceeded 5s" in out
    # Known-bad case: without the conftest nothing stops a run past its limit, so the stop above is the limit's.
    rc, out, _ = run(tmp_path / "bare", body % 7, ini="fleet_run_timeout = 5\n", conftest=False, args=parallel)
    assert rc == 0 and "1 passed" in out, out


def test_the_repo_declares_both_limits():
    ini = configparser.ConfigParser()
    ini.read(REPO / "pytest.ini")
    assert 0 < ini.getint("pytest", "timeout") <= 600
    assert 0 < ini.getint("pytest", "fleet_run_timeout") <= 3600
    ci = (REPO / ".github" / "workflows" / "ci.yml").read_text()
    assert "timeout-minutes:" in ci
