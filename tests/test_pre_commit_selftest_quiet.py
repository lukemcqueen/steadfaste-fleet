"""The pre-commit hook's identity self-tests must keep running on every commit, but
speak only on failure or when FLEET_HOOK_VERBOSE=1 (review finding F14)."""
import os
import re
import subprocess
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parents[1] / "ops" / "scripts" / "pre-commit-score"
GIT_ID = ["-c", "user.name=titus-agent", "-c", "user.email=titus@fleet.local"]
# In a throwaway repo the hook takes its gate scripts from the deployed fleet and
# fails closed without them, so on a host with no deployment (the CI runner)
# these tests cannot reach the self-tests they are about.
_DEPLOYED_GATE = Path.home() / ".steadfaste-fleet" / "scripts" / "reflexion-check.py"
pytestmark = pytest.mark.skipif(
    not (Path.home() / ".steadfaste-fleet" / "agent.env").is_file(),
    reason="no fleet deployment on this host: the hook fails closed before its self-tests",
)


def test_a_deployed_host_has_the_gate_script_the_hook_needs():
    """A deployment that lost the script is broken, not a reason to skip."""
    assert _DEPLOYED_GATE.is_file(), _DEPLOYED_GATE


BREAK = "_detect_orch() { [[ \"${AGENT_ID:-}\" == moses ]]; }  # test: env-influenced identity\n"


def _commit(tmp_path, hook_text, verbose=False):
    repo = tmp_path / "repo"
    repo.mkdir()
    # Scrub FLEET_HOOK_VERBOSE and every inherited GIT_* variable: run from inside a git hook
    # (GIT_DIR, GIT_WORK_TREE, GIT_INDEX_FILE) the throwaway repo's git calls would hit the real one.
    env = {k: v for k, v in os.environ.items() if k != "FLEET_HOOK_VERBOSE" and not k.startswith("GIT_")}
    if verbose:
        env["FLEET_HOOK_VERBOSE"] = "1"
    run = lambda *a: subprocess.run(["git", *a], cwd=repo, capture_output=True, text=True, env=env, timeout=300)
    run("init", "-q")
    run("config", "core.hooksPath", str(repo / ".git" / "hooks"))
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text(hook_text)
    hook.chmod(0o755)
    (repo / "a.txt").write_text("hi\n")
    run("add", "a.txt")
    p = run(*GIT_ID, "commit", "--only", "-m", "x", "--", "a.txt")
    return p.returncode, p.stdout + p.stderr


def _broken_hook(redef=BREAK):
    text = HOOK.read_text()
    marker = "# ── Self-test: orchestrator guard must work on EVERY commit"
    assert marker in text
    return text.replace(marker, redef + marker, 1)


def test_the_helper_ignores_an_inherited_git_environment(tmp_path, monkeypatch):
    """ADV-17047-1: a GIT_DIR from the caller must not redirect the throwaway repo's commits."""
    decoy = tmp_path.joinpath("decoy")
    decoy.mkdir()
    monkeypatch.setenv("GIT_DIR", str(decoy.joinpath(".git")))
    monkeypatch.setenv("GIT_INDEX_FILE", str(decoy.joinpath("index")))
    rc, out = _commit(tmp_path, HOOK.read_text())
    assert rc == 0, out
    assert not decoy.joinpath(".git").exists() and not decoy.joinpath("index").exists()


def test_default_run_prints_no_self_test_lines(tmp_path):
    rc, out = _commit(tmp_path, HOOK.read_text())
    assert rc == 0, out
    assert "Self-test passed" not in out and "Self-test: orchestrator" not in out, out
    assert len(re.findall(r"all checks passed", out)) >= 1, out


def test_verbose_restores_the_lines(tmp_path):
    rc, out = _commit(tmp_path, HOOK.read_text(), verbose=True)
    assert rc == 0, out
    assert "Self-test passed" in out, out


def test_failing_self_test_still_blocks_and_prints(tmp_path):
    rc, out = _commit(tmp_path, _broken_hook())
    assert rc != 0, out
    assert "Self-test FAILED" in out, out


@pytest.mark.parametrize("redef", [
    '_detect_orch() { [[ -z "${AGENT_ID:-}" ]]; }\n',                # orch host demoted by env
    '_is_full_fleet_committer() { [[ -z "${AGENT_ID:-}" ]]; }\n',    # full committer demoted by env
])
def test_env_demotion_blocks_and_prints(tmp_path, redef):
    rc, out = _commit(tmp_path, _broken_hook(redef))
    assert rc != 0, out
    assert "Self-test FAILED" in out, out
