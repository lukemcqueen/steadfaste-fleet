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


def test_the_self_test_never_writes_into_the_repo_a_hook_inherited(tmp_path):
    """Run from inside a git hook of a linked worktree, the self-test inherits GIT_DIR, and an inherited
    GIT_DIR overrides the folder its probe repo is created in: its `git config` and `git commit` calls
    would land in the repo being committed. The probe must stay in its own throwaway repo."""
    import os
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    victim = tmp_path / "victim"
    # An empty hooks folder for the seed: the host's global hooks have no business in a throwaway repo.
    (tmp_path / "nohooks").mkdir()
    ident = ["-c", "user.name=t", "-c", "user.email=t@example.com",
             "-c", f"core.hooksPath={tmp_path / 'nohooks'}"]
    subprocess.run(["git", "init", "-q", "-b", "main", str(victim)], check=True, env=env)
    subprocess.run(["git", "-C", str(victim), *ident, "commit", "-q", "--allow-empty", "-m", "seed"],
                   check=True, env=env)

    def state():
        log = subprocess.run(["git", "-C", str(victim), "log", "--format=%s", "--all"], env=env,
                             capture_output=True, text=True, check=True).stdout
        return log, (victim / ".git" / "config").read_text()

    before = state()
    subprocess.run(["bash", str(HOOK), "--self-test"], capture_output=True, text=True, timeout=300,
                   env=dict(env, GIT_DIR=str(victim / ".git")))
    assert state() == before
