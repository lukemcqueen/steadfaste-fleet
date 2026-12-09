"""Every test in this suite is time-bounded.

A hang used to stall a whole run for 20+ minutes with no output. pytest.ini sets
`timeout = 120` (pytest-timeout), so a hung test now fails on its own, with a
traceback showing where it blocked, and the run goes on.
"""
import configparser
from pathlib import Path

import pytest

pytest_plugins = ["pytester"]

REPO = Path(__file__).resolve().parents[1]


def test_suite_config_bounds_every_test():
    ini = configparser.ConfigParser()
    ini.read(REPO / "pytest.ini")
    assert int(ini["pytest"]["timeout"]) > 0
    for req in ("ops/install/requirements.txt", "requirements-dev.txt"):
        names = [l.split(">=")[0].strip().lower()
                 for l in (REPO / req).read_text().splitlines()
                 if l.strip() and not l.lstrip().startswith("#")]
        assert "pytest-timeout" in names, f"{req} must declare pytest-timeout"


def test_a_hanging_test_fails_fast_instead_of_stalling(pytester):
    pytest.importorskip("pytest_timeout")
    pytester.makeini("[pytest]\ntimeout = 1\n")
    pytester.makepyfile("""
        import threading
        def test_hangs():
            threading.Event().wait()   # blocks forever without a bound
    """)
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider")
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*Timeout*"])


def test_host_reviewer_backend_never_reaches_a_test(tmp_path, monkeypatch):
    """Even with a fleet .env selecting the claude backend, tests see the default."""
    import sys
    sys.path.insert(0, str(REPO / "ops" / "scripts"))
    from fleet_lib import claude_reviewer
    env_file = tmp_path / ".env"
    env_file.write_text("ADVERSARIAL_REVIEW_BACKEND=claude\n")
    monkeypatch.setenv("FLEET_ENV_FILE", str(env_file))
    assert claude_reviewer.is_claude_backend() is False
