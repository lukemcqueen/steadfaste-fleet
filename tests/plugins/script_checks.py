"""Run a script-style check file (Python or .sh; exit status 0 = pass) as one pytest test.

Some tests/test_*.py files are scripts, so that they also run on a host without pytest. pytest found no
test in them, and 28 files said nothing in a full run (2026-12-29). Such a file carries:

    def test_every_check_passes():
        from script_checks import assert_script_passes
        assert_script_passes(__file__)

The script runs in its own process with a throwaway HOME and without the variables that point at a deployed fleet or
at another copy of the subject, so it finds no fleet state of this host. A line it prints that starts with SKIP is
shown as a pytest warning: that check did not run.
That HOME has a `steadfaste-fleet` link to this checkout, because several scripts find the repository there.
Write a new test as pytest functions; this is for the files that are scripts already.
"""
import os
import subprocess
import sys
import tempfile
import warnings
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
# Where the fleet is deployed, and the scripts' own "test this other copy" switches.
DROPPED = ("FLEET_", "HERMES_", "GOVERNANCE_", "LOOP_")
DROPPED_NAMES = {"REPO", "SERVER_UNDER_TEST", "PC_WATCHDOG_PATH", "NVA_AUDIT_PATH", "WD_WATCHDOG_PATH",
                 "PUSH_RECEIPT_E2E"}


def assert_script_passes(path, timeout=100):
    with tempfile.TemporaryDirectory(prefix="script-checks-") as home:
        os.symlink(REPO, os.path.join(home, "steadfaste-fleet"))
        env = {k: v for k, v in os.environ.items() if not k.startswith(DROPPED) and k not in DROPPED_NAMES}
        env.update(HOME=home, PYTHONPATH=str(REPO / "ops" / "scripts"))
        runner = "bash" if str(path).endswith(".sh") else sys.executable
        if runner == "bash":
            # The throwaway HOME hides the fleet venv, and on macOS no other python has PyYAML.
            env.setdefault("PYTHON", sys.executable)
        done = subprocess.run([runner, str(path)], cwd=REPO, env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=timeout)
    assert done.returncode == 0, f"{path} exited {done.returncode}\n{(done.stdout + done.stderr)[-4000:]}"
    assert done.stdout.strip(), f"{path} printed nothing, so nothing shows that its checks ran"
    for line in done.stdout.splitlines():
        if line.startswith("SKIP"):
            warnings.warn(f"{Path(path).name}: {line}", stacklevel=2)
