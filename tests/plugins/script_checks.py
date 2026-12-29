"""Run a script-style check file (Python or .sh; exit status 0 = pass) as one pytest test.

Some tests/test_*.py files are scripts, so that they also run on a host without pytest. pytest imported them and ran
none of their checks: 29 files said nothing in a full run (2026-12-29). Such a file carries:

    def test_every_check_passes():
        from script_checks import assert_script_passes
        assert_script_passes(__file__)

The script runs in its own process with a throwaway HOME, so it can neither read nor change this host's fleet state.
That HOME has a `steadfaste-fleet` link to this checkout, because several scripts find the repository there.
Write a new test as pytest functions; this is for the files that are scripts already.
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def assert_script_passes(path, timeout=100):
    with tempfile.TemporaryDirectory(prefix="script-checks-") as home:
        os.symlink(REPO, os.path.join(home, "steadfaste-fleet"))
        env = dict(os.environ, HOME=home, PYTHONPATH=str(REPO / "ops" / "scripts"))
        runner = "bash" if str(path).endswith(".sh") else sys.executable
        done = subprocess.run([runner, str(path)], cwd=REPO, env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=timeout)
    assert done.returncode == 0, f"{path} exited {done.returncode}\n{(done.stdout + done.stderr)[-4000:]}"
    assert done.stdout.strip(), f"{path} printed nothing, so nothing shows that its checks ran"
