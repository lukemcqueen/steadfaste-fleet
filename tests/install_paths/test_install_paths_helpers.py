"""paths.inc.sh (plan H1): fleet_abs, fleet_path_inside, fleet_is_source_root,
fleet_resolve_source_dir, fleet_has_hermes, fleet_cli, fleet_seam, direct-exec verbs."""
from __future__ import annotations

import os

import pytest

from fleet_fixture import BASH32, INSTALL, needs_bash32

PATHS = INSTALL / "paths.inc.sh"
FIX_TEXT = "rerun ops/install/install.sh (or quick-start.sh) from your clone, or fix or remove"
SEAMS = {
    "FLEET_TEST_FAIL_AT": "",
    "FLEET_BASH4_CANDIDATES": "/opt/homebrew/bin/bash:/usr/local/bin/bash:/opt/local/bin/bash",
    "FLEET_TTY": "/dev/tty",
    "FLEET_SCAN_ROOTS": "/home:/opt:/srv:/var/www:/var/repo:/Users",
    "FLEET_TEST_CLONE_URL": "https://github.com/lukemcqueen/steadfaste-fleet.git",
}


def sh(env, body, interp="bash", **kw):
    return env.bash(f'set -euo pipefail; . "$INSTALL/paths.inc.sh"; {body}', interp=interp, **kw)


# ── fleet_abs / fleet_path_inside ───────────────────────────────────────────

def test_fleet_abs_rejects_relative_and_dot_components(fleet_env):
    for bad in ("rel/path", "./x", f"{fleet_env.home}/a/../b", f"{fleet_env.home}/./b", ""):
        r = sh(fleet_env, f'fleet_abs "{bad}"')
        assert r.returncode != 0, bad


def test_fleet_abs_canonicalises_write_free(fleet_env):
    real = fleet_env.tmp / "real"
    real.mkdir()
    (fleet_env.tmp / "link").symlink_to(real)
    before = fleet_env.snapshot(fleet_env.tmp)
    r = sh(fleet_env, f'fleet_abs "{fleet_env.tmp}/link/not/yet/there/"')
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == f"{os.path.realpath(real)}/not/yet/there"
    assert fleet_env.snapshot(fleet_env.tmp) == before, "fleet_abs must create nothing"
    assert sh(fleet_env, 'fleet_abs /').stdout.strip() == "/"


@pytest.mark.parametrize("c,p,inside", [
    ("a", "a", True), ("a/b", "a", True), ("a", "a/b", False), ("ab", "a", False),
    ("x/y", "a", False)])
def test_fleet_path_inside(fleet_env, c, p, inside):
    h = fleet_env.home
    r = sh(fleet_env, f'fleet_path_inside "{h}/{c}" "{h}/{p}"')
    assert (r.returncode == 0) is inside


# ── fleet_is_source_root ────────────────────────────────────────────────────

def test_source_root_needs_all_markers_and_accepts_worktree_git_file(fleet_env):
    clone = fleet_env.make_clone(fleet_env.home / "steadfaste-fleet")
    assert sh(fleet_env, f'fleet_is_source_root "{clone}"').returncode == 0
    wt = fleet_env.home / "wt"
    fleet_env.git("-C", str(clone), "worktree", "add", "-q", str(wt))
    assert (wt / ".git").is_file()
    assert sh(fleet_env, f'fleet_is_source_root "{wt}"').returncode == 0
    nogit = fleet_env.home / "nogit"
    (nogit / "ops" / "scripts").mkdir(parents=True)
    (nogit / "AGENTS.md").write_text("x")
    (nogit / "ops" / "scripts" / "fleet-update.sh").write_text("x")
    assert sh(fleet_env, f'fleet_is_source_root "{nogit}"').returncode != 0


def test_source_root_refuses_either_inside_direction_with_deploy(fleet_env):
    inside = fleet_env.make_clone(fleet_env.deploy / "x" / "steadfaste-fleet")
    assert sh(fleet_env, f'fleet_is_source_root "{inside}"').returncode != 0
    outer = fleet_env.make_clone(fleet_env.home / "outer")
    r = sh(fleet_env, f'fleet_is_source_root "{outer}"',
           extra_env={"FLEET_DEPLOY_HOME": str(outer / "deploy")})
    assert r.returncode != 0


# ── fleet_resolve_source_dir ────────────────────────────────────────────────

def _state(env):
    return env.deploy / "state"


def test_resolve_order_defaults_and_not_found(fleet_env):
    r = sh(fleet_env, "fleet_resolve_source_dir cli || echo rc=$?")
    assert "rc=2" in r.stdout and "not found" in r.stderr
    g = fleet_env.make_clone(fleet_env.home / "git" / "steadfaste-fleet")
    assert sh(fleet_env, "fleet_resolve_source_dir cli").stdout.strip() == str(g)
    d = fleet_env.make_clone(fleet_env.home / "steadfaste-fleet")
    assert sh(fleet_env, "fleet_resolve_source_dir cli").stdout.strip() == str(d)


def test_valid_fleet_repo_wins_over_invalid_record(fleet_env):
    y = fleet_env.make_clone(fleet_env.home / "y")
    _state(fleet_env).mkdir(parents=True)
    (_state(fleet_env) / "source-dir").write_text(str(fleet_env.home / "gone") + "\n")
    r = sh(fleet_env, "fleet_resolve_source_dir update", extra_env={"FLEET_REPO": str(y)})
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == str(y)


@pytest.mark.parametrize("mode", ["update", "cli"])
def test_invalid_fleet_repo_is_fatal_with_fix_text(fleet_env, mode):
    fleet_env.make_clone(fleet_env.home / "steadfaste-fleet")
    r = sh(fleet_env, f"fleet_resolve_source_dir {mode} || echo rc=$?",
           extra_env={"FLEET_REPO": str(fleet_env.home / "nope")})
    assert "rc=1" in r.stdout
    assert str(fleet_env.home / "nope") in r.stderr and FIX_TEXT in r.stderr
    assert "unset FLEET_REPO" in r.stderr


@pytest.mark.parametrize("mode", ["update", "cli"])
def test_invalid_record_is_fatal_first_hit(fleet_env, mode):
    fleet_env.make_clone(fleet_env.home / "steadfaste-fleet")   # a valid default exists
    _state(fleet_env).mkdir(parents=True)
    bad = fleet_env.home / "stale"
    (_state(fleet_env) / "source-dir").write_text(f"{bad}\n")
    r = sh(fleet_env, f"fleet_resolve_source_dir {mode} || echo rc=$?")
    assert "rc=1" in r.stdout, r.stdout
    assert str(bad) in r.stderr
    assert f"{FIX_TEXT} {_state(fleet_env) / 'source-dir'}" in r.stderr


def test_invalid_record_uninstall_not_found_doctor_reported(fleet_env):
    _state(fleet_env).mkdir(parents=True)
    bad = fleet_env.home / "stale"
    (_state(fleet_env) / "source-dir").write_text(f"{bad}\n")
    r = sh(fleet_env, "fleet_resolve_source_dir uninstall || echo rc=$?")
    assert "rc=2" in r.stdout and "not found" in r.stderr
    r = sh(fleet_env, "fleet_resolve_source_dir doctor || echo rc=$?")
    assert f"INVALID\tstate/source-dir\t{bad}" in r.stdout and "rc=3" in r.stdout


def test_repo_dir_only_in_update_mode_and_ignored_with_warning_if_invalid(fleet_env):
    d = fleet_env.make_clone(fleet_env.home / "steadfaste-fleet")
    other = fleet_env.make_clone(fleet_env.home / "other")
    r = sh(fleet_env, "fleet_resolve_source_dir update", extra_env={"REPO_DIR": str(other)})
    assert r.stdout.strip() == str(other)
    r = sh(fleet_env, "fleet_resolve_source_dir cli", extra_env={"REPO_DIR": str(other)})
    assert r.stdout.strip() == str(d)
    r = sh(fleet_env, "fleet_resolve_source_dir update",
           extra_env={"REPO_DIR": str(fleet_env.home / "bogus")})
    assert r.returncode == 0 and r.stdout.strip() == str(d)
    assert "ignoring REPO_DIR" in r.stderr


def test_walk_up_finds_the_clone_holding_the_helpers(fleet_env):
    clone = fleet_env.make_clone(fleet_env.home / "work" / "clone", full=True)
    r = fleet_env.run(["bash", clone / "ops/scripts/install/paths.inc.sh", "resolve", "cli"])
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == str(clone)


def test_walk_up_hit_inside_deploy_dir_is_skipped(fleet_env):
    # A deployed helper copy whose ancestors carry the markers must not resolve to them.
    inc = fleet_env.deploy / "scripts" / "install"
    inc.mkdir(parents=True)
    (inc / "paths.inc.sh").write_bytes(PATHS.read_bytes())
    (fleet_env.deploy / "AGENTS.md").write_text("x")
    (fleet_env.deploy / "ops" / "scripts").mkdir(parents=True)
    (fleet_env.deploy / "ops" / "scripts" / "fleet-update.sh").write_text("x")
    (fleet_env.deploy / ".git").mkdir()
    d = fleet_env.make_clone(fleet_env.home / "steadfaste-fleet")
    r = fleet_env.run(["bash", inc / "paths.inc.sh", "resolve", "cli"])
    assert r.stdout.strip() == str(d), (r.stdout, r.stderr)


def test_no_write_by_default(fleet_env):
    fleet_env.make_clone(fleet_env.home / "steadfaste-fleet")
    assert sh(fleet_env, "fleet_resolve_source_dir cli").returncode == 0
    assert not _state(fleet_env).exists()


def test_write_records_both_when_absent(fleet_env):
    d = fleet_env.make_clone(fleet_env.home / "steadfaste-fleet")
    r = sh(fleet_env, "fleet_resolve_source_dir update --write")
    assert r.returncode == 0, r.stderr
    assert (_state(fleet_env) / "source-dir").read_text().strip() == str(d)
    assert (_state(fleet_env) / "source-dir.install").read_text().strip() == str(d)
    assert not list(_state(fleet_env).glob("*.tmp.*")), "atomic write leaves no tmp file"


def test_write_baseline_copies_the_record_not_a_differing_fleet_repo(fleet_env):
    x = fleet_env.make_clone(fleet_env.home / "x")
    y = fleet_env.make_clone(fleet_env.home / "y")
    _state(fleet_env).mkdir(parents=True)
    (_state(fleet_env) / "source-dir").write_text(f"{x}\n")
    r = sh(fleet_env, "fleet_resolve_source_dir cli --write", extra_env={"FLEET_REPO": str(y)})
    assert r.returncode == 0 and r.stdout.strip() == str(y)
    assert (_state(fleet_env) / "source-dir").read_text().strip() == str(x)
    assert (_state(fleet_env) / "source-dir.install").read_text().strip() == str(x)


def test_write_force_overwrites_both(fleet_env):
    x = fleet_env.make_clone(fleet_env.home / "x")
    y = fleet_env.make_clone(fleet_env.home / "y")
    _state(fleet_env).mkdir(parents=True)
    for n in ("source-dir", "source-dir.install"):
        (_state(fleet_env) / n).write_text(f"{x}\n")
    r = sh(fleet_env, "fleet_resolve_source_dir cli --write=force", extra_env={"FLEET_REPO": str(y)})
    assert r.returncode == 0, r.stderr
    for n in ("source-dir", "source-dir.install"):
        assert (_state(fleet_env) / n).read_text().strip() == str(y)


def test_unknown_mode_or_option_is_refused(fleet_env):
    assert sh(fleet_env, "fleet_resolve_source_dir bogus || echo rc=$?").stdout.strip() == "rc=2"
    assert sh(fleet_env, "fleet_resolve_source_dir cli --wrte || echo rc=$?").stdout.strip() == "rc=2"


# ── fleet_has_hermes / fleet_cli ────────────────────────────────────────────

def test_fleet_has_hermes_three_signals(fleet_env):
    assert sh(fleet_env, "fleet_has_hermes || echo no").stdout.strip() == "no"
    cfg = fleet_env.home / ".hermes" / "config.yaml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text("x: 1\n")
    assert sh(fleet_env, "fleet_has_hermes && echo yes").stdout.strip() == "yes"
    cfg.unlink()
    venv = fleet_env.deploy / "hermes-agent" / "venv" / "bin"
    venv.mkdir(parents=True)
    (venv / "hermes").write_text("#!/bin/sh\n")
    (venv / "hermes").chmod(0o755)
    assert sh(fleet_env, "fleet_has_hermes && echo yes").stdout.strip() == "yes"
    (venv / "hermes").unlink()
    fleet_env.stub("hermes")
    assert sh(fleet_env, "fleet_has_hermes && echo yes").stdout.strip() == "yes"


def test_fleet_cli_resolves_absolute_or_fails(fleet_env):
    assert sh(fleet_env, "fleet_cli claude || echo none").stdout.strip() == "none"
    stub = fleet_env.stub("claude")
    assert sh(fleet_env, "fleet_cli claude").stdout.strip() == str(stub)
    local = fleet_env.home / ".local" / "bin"
    local.mkdir(parents=True)
    (local / "codex").write_text("#!/bin/sh\n")
    (local / "codex").chmod(0o755)
    assert sh(fleet_env, "fleet_cli codex").stdout.strip() == str(local / "codex")
    assert sh(fleet_env, "fleet_cli ../x || echo none").stdout.strip() == "none"


# ── seams ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", sorted(SEAMS))
def test_each_seam_is_ignored_without_fleet_test(fleet_env, name):
    r = sh(fleet_env, f"fleet_seam {name}", extra_env={name: "/seam/value"}, unset=("FLEET_TEST",))
    assert r.stdout.strip() == SEAMS[name]
    assert f"ignoring {name}" in r.stderr
    r = sh(fleet_env, f"fleet_seam {name}", extra_env={name: "/seam/value"})
    assert r.stdout.strip() == "/seam/value"
    r = sh(fleet_env, f"fleet_seam {name}", unset=("FLEET_TEST", "FLEET_SCAN_ROOTS"))
    assert r.stdout.strip() == SEAMS[name] and r.stderr == ""


def test_unknown_seam_and_fail_at(fleet_env):
    assert sh(fleet_env, "fleet_seam BOGUS || echo rc=$?").stdout.strip() == "rc=2"
    r = sh(fleet_env, "fleet_fail_at here || echo failed", extra_env={"FLEET_TEST_FAIL_AT": "here"})
    assert "failed" in r.stdout and "simulated failure" in r.stderr
    r = sh(fleet_env, "fleet_fail_at here || echo failed",
           extra_env={"FLEET_TEST_FAIL_AT": "here"}, unset=("FLEET_TEST",))
    assert "failed" not in r.stdout


# ── direct-exec verbs ───────────────────────────────────────────────────────

def test_direct_exec_verbs_and_sourcing_runs_none(fleet_env):
    d = fleet_env.make_clone(fleet_env.home / "steadfaste-fleet")
    r = fleet_env.run(["bash", fleet_env.inc / "paths.inc.sh", "resolve", "cli"])
    assert r.returncode == 0 and r.stdout.strip() == str(d)
    r = fleet_env.run(["bash", fleet_env.inc / "paths.inc.sh", "seam", "FLEET_TTY"])
    assert r.stdout.strip() == "/dev/tty"
    r = fleet_env.run(["bash", PATHS, "bogus"])
    assert r.returncode == 2 and "Usage" in r.stderr
    r = sh(fleet_env, "echo sourced-ok", extra_env={})
    assert r.stdout.strip() == "sourced-ok"


# ── bash 3.2 ────────────────────────────────────────────────────────────────

@needs_bash32
def test_helpers_under_bash_3_2(fleet_env):
    r = fleet_env.run([BASH32, "-c", 'echo "${BASH_VERSINFO[0]}.${BASH_VERSINFO[1]}"'])
    assert r.stdout.strip() == "3.2"
    d = fleet_env.make_clone(fleet_env.home / "steadfaste-fleet")
    r = sh(fleet_env, f"""fleet_abs "{fleet_env.home}/a/b"; fleet_path_inside "{d}/x" "{d}" && echo in;
           fleet_is_source_root "{d}" && echo root; fleet_resolve_source_dir cli --write;
           fleet_seam FLEET_TTY; fleet_cli git""", interp=BASH32)
    assert r.returncode == 0, r.stderr
    lines = r.stdout.split()
    assert lines[:4] == [f"{fleet_env.home}/a/b", "in", "root", str(d)]
    assert (fleet_env.deploy / "state" / "source-dir").read_text().strip() == str(d)
    r = fleet_env.run([BASH32, PATHS, "bogus"])
    assert r.returncode == 2
