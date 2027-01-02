"""Preflight checks and stock macOS Bash compatibility."""
from __future__ import annotations

import pytest

from fleet_fixture import BASH32, REPO, needs_bash32

GIT_MSG = "git is required — macOS: xcode-select --install; Linux: your package manager"


def pre(env, body, **kw):
    return env.bash(f'set -euo pipefail; . "$INSTALL/prereqs.inc.sh"; {body}', **kw)


def python_stub(env, version: str):
    """python3 that reports `version` and passes/fails the >=3.11 gate like the real one."""
    major, minor = (int(x) for x in version.split("."))
    env.stub("python3", f'echo "{version}"; exit 0')
    return major, minor


# ── git / python ────────────────────────────────────────────────────────────

def test_git_ok_and_failing_shim_counts_as_missing(fleet_env):
    assert pre(fleet_env, "fleet_check_git").returncode == 0
    fleet_env.stub("git", rc=1)    # a CLT shim that exists but cannot run
    r = pre(fleet_env, "fleet_check_git")
    assert r.returncode == 1 and r.stderr.strip() == GIT_MSG


@pytest.mark.parametrize("version,ok", [("3.10", False), ("3.11", True), ("3.12", True),
                                        ("2.7", False)])
def test_python_version_gate(fleet_env, version, ok):
    python_stub(fleet_env, version)
    r = pre(fleet_env, "fleet_check_python")
    assert (r.returncode == 0) is ok
    if not ok:
        assert r.stderr.strip() == (f"python3 >= 3.11 is required (found {version}) — "
                                    "macOS: brew install python@3.12")


def test_python_missing_reports_none(fleet_env):
    fleet_env.stub("python3", rc=127)
    r = pre(fleet_env, "fleet_check_python")
    assert r.returncode == 1 and "(found none)" in r.stderr


@needs_bash32
def test_preflight_under_bash32(fleet_env):
    fleet_env.stub("brew")
    before = fleet_env.snapshot()
    r = pre(fleet_env, 'echo "${BASH_VERSINFO[0]}.${BASH_VERSINFO[1]}"; fleet_preflight --check',
            interp=BASH32)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "3.2"
    assert fleet_env.calls_of("brew") == []
    assert fleet_env.snapshot() == before


@needs_bash32
def test_update_runs_on_system_bash_without_reexec(fleet_env):
    clone = fleet_env.make_clone(fleet_env.home / "steadfaste-fleet", full=True)
    r = fleet_env.run([BASH32, clone / "ops/scripts/fleet-update.sh", "--status"],
                      extra_env={"FLEET_REPO": str(clone)})
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert "Repo HEAD:" in r.stdout


def test_preflight_stops_at_first_failure(fleet_env):
    fleet_env.stub("git", rc=1)
    fleet_env.stub("brew")
    r = pre(fleet_env, "fleet_preflight")
    assert r.returncode == 1 and r.stderr.strip() == GIT_MSG
    assert fleet_env.calls_of("brew") == []


def test_never_installs_homebrew():
    src = (REPO / "ops/scripts/install/prereqs.inc.sh").read_text()
    assert "Homebrew/install" not in src and "brew.sh/install" not in src
