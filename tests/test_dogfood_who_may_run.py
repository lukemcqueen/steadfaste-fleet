"""Whoever the push hook sends to fleet-dogfood.sh must be allowed to run it.

The hook required full fleet-committers to dogfood while the script ran only on
orchestrators, so their every push was refused (2026-12-11).
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "ops" / "scripts"


def function(script: str, name: str) -> str:
    text = (SCRIPTS / script).read_text()
    start = text.index(f"{name}() {{")
    return text[start:text.index("\n}\n", start)]


@pytest.mark.parametrize("name", ["_detect_orch", "_is_full_fleet_committer"])
def test_the_hook_and_the_script_use_one_rule(name):
    assert function("fleet-dogfood.sh", name) == function("pre-push-pull", name)


def run_dogfood(tmp_path: Path, row: str, arg="--not-an-option") -> subprocess.CompletedProcess:
    """Run the real script with an unknown argument: parsed only past the gate."""
    home = tmp_path / "home"
    repo = home / "steadfaste-fleet"
    (repo / "docs").mkdir(parents=True)
    (repo / "ops" / "scripts" / "manage").mkdir(parents=True)
    env = {**os.environ, "HOME": str(home), "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_NOSYSTEM": "1"}
    # The rule reads the account's home from getent where there is one.
    account = home
    if shutil.which("getent"):
        out = subprocess.run(["getent", "passwd", str(os.getuid())],
                             capture_output=True, text=True).stdout
        account = out.split(":")[5] if out.count(":") >= 5 else home
    (repo / "docs" / "fleet-committers.txt").write_text(row.format(home=account))
    for args in (["init", "-q"], ["add", "-A"],
                 ["-c", "user.name=t", "-c", "user.email=t@example.com",
                  "commit", "-qm", "seed"]):
        subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)
    return subprocess.run(["bash", str(SCRIPTS / "fleet-dogfood.sh"), arg],
                          capture_output=True, text=True, env=env, timeout=60)


def test_a_full_committer_gets_past_the_gate(tmp_path):
    done = run_dogfood(tmp_path, "{home} full\n")
    assert done.returncode == 2 and "unknown arg" in done.stdout, done.stdout


@pytest.mark.parametrize("allowed", [True, False])
def test_recovery_authorization_has_the_same_gate_and_does_not_deploy(tmp_path, allowed):
    result = run_dogfood(tmp_path, "{home} full\n" if allowed else "{home}\n", "--authorize-only")
    assert result.returncode == (0 if allowed else 1), result.stdout + result.stderr
    assert not (tmp_path / "home/.steadfaste-fleet/state/dogfood-runs.jsonl").exists()


@pytest.mark.parametrize("row", ["{home}\n", "{home}/other full\n", "# {home} full\n"])
def test_anyone_else_is_refused(tmp_path, row):
    done = run_dogfood(tmp_path, row)
    assert done.returncode == 1 and "full fleet-committers only" in done.stdout, done.stdout
