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
