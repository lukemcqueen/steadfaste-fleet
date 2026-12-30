"""A green run that tests less than it claims is worse than a red one.

Measured on this fleet 2026-10-13 — same command, same host, ONLY the environment differing:

    caller's PYTHONPATH inherited       1817 collected, 4 collection ERRORS
    env -u PYTHONPATH -u PYTHONHOME     1845 collected, no errors

28 tests were silently absent, 4 modules did not import at all, and the runner still printed
"N passed". Every agent session inherits a PYTHONPATH, so the contaminated case is the DEFAULT case,
not an exotic one — and the pre-commit scoring path runs the suite from inside such a session.

This asserts that the environment the suite is being run in can import every test module. Through
`tests/run-tests.sh` (which cleanses the environment) it passes; run any other way from a
contaminated session it FAILS LOUDLY instead of quietly reporting a smaller suite as green.
"""

import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent


def _this_run_collected_everything(session) -> bool:
    """A full run has itself imported every file, and it cannot end green when one of them failed to import
    (test_known_bad_a_run_with_a_file_that_cannot_be_imported_is_not_green), so there is nothing left to try."""
    config = session.config
    narrowed = any(config.getoption(o, None) for o in ("keyword", "markexpr", "deselect", "ignore", "ignore_glob", "lf"))
    whole = any((REPO / a).resolve() in (REPO, REPO / "tests") for a in config.args)
    return whole and not narrowed


@pytest.mark.parametrize("flags", [[], ["--continue-on-collection-errors"]])
def test_known_bad_a_run_with_a_file_that_cannot_be_imported_is_not_green(tmp_path, flags):
    (tmp_path / "test_good.py").write_text("def test_a():\n    pass\n")
    (tmp_path / "test_bad.py").write_text("import no_such_module\n")
    run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *flags, str(tmp_path)],
                         cwd=tmp_path, capture_output=True, text=True, timeout=100)
    assert run.returncode != 0 and "ERROR" in run.stdout and "test_bad.py" in run.stdout, run.stdout


def test_the_environment_can_collect_the_whole_suite(request):
    if _this_run_collected_everything(request.session):
        return
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", str(REPO / "tests"), "--collect-only", "-q",
         "-p", "no:cacheprovider"],
        capture_output=True,
        text=True,
        cwd=str(REPO),
        timeout=600,
    )
    out = proc.stdout + proc.stderr

    errors = re.search(r"(\d+) errors? during collection", out)
    if errors:
        bad = [ln.strip() for ln in out.splitlines() if ln.startswith("E ")][:4]
        raise AssertionError(
            f"{errors.group(1)} test module(s) cannot be imported in this environment, so their "
            "tests are ABSENT from the run even though it reports a pass count:\n  "
            + "\n  ".join(bad)
            + "\n\nRun the suite through tests/run-tests.sh, which unsets PYTHONPATH/PYTHONHOME. "
            "A foreign site-packages shadowing the venv's own build raises ImportError that reads "
            "like a broken host rather than a contaminated caller."
        )

    collected = re.findall(r"(\d+) tests collected", out)
    assert collected, "pytest reported no collection summary at all:\n" + out[-1500:]
    # Deliberately NOT a repo-specific magic number. An earlier draft asserted > 1000, which is only
    # true of THIS repo's suite: in a smaller repo, or any non-cortex repo, it would fail a healthy
    # environment. What must be true anywhere is that pytest collected SOMETHING — a suite that
    # collects nothing is not a pass, and the errors check above has already ruled out silently
    # absent modules.
    assert int(collected[-1]) > 0, (
        "pytest collected no tests at all — a suite that collects nothing is not a pass:\n"
        + out[-1500:]
    )