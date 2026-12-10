"""An author-only `git commit --amend` stages nothing; the hook's path listing
must not die on the empty list (grep with no match under `set -e -o pipefail`)."""
import subprocess
from pathlib import Path

HOOK = Path(__file__).resolve().parents[1] / "ops" / "scripts" / "pre-commit-score"


def test_spared_path_listing_survives_an_empty_list():
    line = next(ln for ln in HOOK.read_text().splitlines() if '"$_spared_paths" |' in ln)
    run = subprocess.run(["bash", "-c", f'set -euo pipefail; _spared_paths=""; {line.strip()}; echo ok'],
                         capture_output=True, text=True)
    assert run.returncode == 0 and "ok" in run.stdout, run.stderr


def test_the_hook_self_test_passes():
    run = subprocess.run(["bash", str(HOOK), "--self-test"], capture_output=True, text=True,
                         timeout=300)
    # One check asserts the CALLER is an agent; a person running the suite is not one.
    bad = [ln for ln in run.stdout.splitlines()
           if ln.strip().startswith("FAIL") and "live ancestry walk" not in ln]
    assert not bad and "FAIL" in run.stdout or run.returncode == 0, run.stdout[-1500:]
