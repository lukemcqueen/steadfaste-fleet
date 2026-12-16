"""fleet.py: `fleet install` (plan I5), `fleet update` (U2), `fleet doctor` and
`fleet uninstall` delegation (§6, X1), unknown command → exit 2.

Every run uses a fixture clone's OWN launcher (never this worktree's), the fixture's
stub deploy and deployed doctor stub, and stub harness CLIs.
"""
from __future__ import annotations

import pytest

from fleet_fixture import FLEET_HOOK_TEXT, REPO, macos_launchd

ENV_LOGGER = r'''#!/bin/bash
echo "fleet-update-src args=[$*] FLEET_REPO=${FLEET_REPO:-} REPO_DIR=${REPO_DIR:-unset}" >> "$FLEET_STUB_LOG"
exit 0
'''


def fleet(env, clone, *args, **kw):
    return env.run(["bash", clone / "ops/scripts/fleet/bin/fleet", *args], timeout=600, **kw)


def installed(env, name="steadfaste-fleet"):
    """A clone recorded as the source dir with a (stub) deploy in place."""
    clone = env.make_clone(env.home / name, full=True)
    env.stub_deploy(clone)
    r = env.run(["bash", clone / "ops/scripts/fleet-update.sh"])
    assert r.returncode == 0
    r = env.run(["bash", clone / "ops/scripts/install/paths.inc.sh", "resolve", "cli",
                 "--write=force"], extra_env={"FLEET_REPO": str(clone)})
    assert r.returncode == 0, r.stderr
    return clone


# ── fleet install (I5) ──────────────────────────────────────────────────────

def test_install_no_arg_wires_allowed_and_reports_missing_cli_without_failing(fleet_env):
    clone = installed(fleet_env)
    (fleet_env.home / ".pi" / "agent").mkdir(parents=True)     # pi present, no pi CLI
    fleet_env.stub("claude")
    r = fleet(fleet_env, clone, "install")
    assert r.returncode == 0, (r.stdout[-3000:], r.stderr[-3000:])
    assert "pi: NOT wired — pi CLI not found" in r.stdout
    assert "register: ops/scripts/install/install-claude-mcp.sh" in r.stdout
    assert fleet_env.calls_of("claude") != []
    assert "fleet install: done" in r.stdout


def test_install_named_harness_without_cli_is_a_failure(fleet_env):
    clone = installed(fleet_env)
    r = fleet(fleet_env, clone, "install", "codex")
    assert r.returncode == 1
    assert "codex: NOT wired — codex CLI not found" in r.stdout
    assert "FAILED — codex (CLI not found)" in r.stdout


def test_install_unknown_harness_or_option_exit_2(fleet_env):
    clone = installed(fleet_env)
    assert fleet(fleet_env, clone, "install", "no-such-harness").returncode == 2
    assert fleet(fleet_env, clone, "install", "--bogus").returncode == 2


def test_install_no_arg_keeps_opt_outs_named_clears_them(fleet_env):
    clone = installed(fleet_env)
    fleet_env.stub("claude")
    marker = fleet_env.deploy / "state" / "harness-optout" / "claude-code"
    marker.parent.mkdir(parents=True)
    marker.write_text("x\n")
    r = fleet(fleet_env, clone, "install")
    assert r.returncode == 0, r.stderr[-2000:]
    assert marker.exists() and "register: ops/scripts/install/install-claude" not in r.stdout
    r = fleet(fleet_env, clone, "install", "claude-code")
    assert r.returncode == 0, r.stderr[-2000:]
    assert not marker.exists() and "cleared opt-out for claude-code" in r.stdout
    assert "register: ops/scripts/install/install-claude-mcp.sh" in r.stdout


def test_install_is_idempotent(fleet_env):
    clone = installed(fleet_env)
    fleet_env.stub("claude")
    assert fleet(fleet_env, clone, "install").returncode == 0
    first = fleet_env.snapshot()
    r = fleet(fleet_env, clone, "install")
    assert r.returncode == 0, r.stderr[-2000:]
    second = fleet_env.snapshot()
    changed = sorted(k for k in set(first) | set(second) if first.get(k) != second.get(k))
    assert changed == [], f"a second `fleet install` changed: {changed[:20]}"


@macos_launchd
def test_install_sets_global_hookspath_and_update_job_names_the_record(fleet_env):
    clone = installed(fleet_env)
    (fleet_env.deploy / "scripts" / "pre-commit-score").write_text(FLEET_HOOK_TEXT)
    r = fleet(fleet_env, clone, "install")
    assert r.returncode == 0, r.stderr[-2000:]
    hp = fleet_env.git("config", "--global", "core.hooksPath").stdout.strip()
    assert hp == str(fleet_env.deploy / "hooks")
    plist = (fleet_env.home / "Library/LaunchAgents/com.fleet.update.plist").read_text()
    assert f"<string>{clone}</string>" in plist


def test_install_hermes_crons_gate(fleet_env):
    clone = installed(fleet_env)
    fleet_env.stub("hermes")
    r = fleet(fleet_env, clone, "install")
    assert "── Hermes crons" in r.stdout
    assert "skipped — hermes" not in r.stdout.split("── Hermes crons")[1]
    marker = fleet_env.deploy / "state" / "harness-optout" / "hermes"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("x\n")
    r = fleet(fleet_env, clone, "install")
    assert "skipped — hermes is not allowed" in r.stdout


# ── fleet update (U2) ───────────────────────────────────────────────────────

def _origin_and_src(env):
    origin = env.make_clone(env.tmp / "origin" / "steadfaste-fleet", full=True)
    (origin / "ops/scripts/fleet-update.sh").write_text(ENV_LOGGER)
    env.git("-C", str(origin), "commit", "-q", "-am", "env logger")
    src = env.home / "steadfaste-fleet"
    env.git("clone", "-q", str(origin), str(src))
    return origin, src


def _src_runs(env):
    return [l for l in (env.calls.read_text().splitlines() if env.calls.exists() else [])
            if l.startswith("fleet-update-src")]


def test_update_pulls_then_runs_the_source_copy_with_fleet_repo(fleet_env):
    origin, src = _origin_and_src(fleet_env)
    (origin / "NEW.md").write_text("new\n")
    fleet_env.git("-C", str(origin), "add", "NEW.md")
    fleet_env.git("-C", str(origin), "commit", "-q", "-m", "new upstream")
    r = fleet(fleet_env, src, "update", "--delta", extra_env={"REPO_DIR": "/nowhere"})
    assert r.returncode == 0, r.stderr[-2000:]
    assert (src / "NEW.md").exists(), "pulled before deploying"
    assert _src_runs(fleet_env) == [f"fleet-update-src args=[--delta] FLEET_REPO={src} REPO_DIR=unset"]
    st = fleet_env.deploy / "state"
    assert (st / "source-dir").read_text().strip() == str(src)
    assert (st / "source-dir.install").read_text().strip() == str(src)


@pytest.mark.parametrize("flags", [[], ["--no-pull"]])
def test_update_dirty_tree_aborts_and_records_nothing(fleet_env, flags):
    _, src = _origin_and_src(fleet_env)
    (src / "AGENTS.md").write_text("local edit\n")
    r = fleet(fleet_env, src, "update", *flags)
    assert r.returncode == 1 and "uncommitted changes" in r.stderr
    assert _src_runs(fleet_env) == []
    assert not (fleet_env.deploy / "state" / "source-dir").exists()


def test_update_allow_dirty_no_pull_and_repo_dir_ignored(fleet_env):
    _, src = _origin_and_src(fleet_env)
    (src / "AGENTS.md").write_text("local edit\n")
    r = fleet(fleet_env, src, "update", "--allow-dirty", "--no-pull",
              extra_env={"REPO_DIR": str(fleet_env.home)})
    assert r.returncode == 0, r.stderr[-2000:]
    assert _src_runs(fleet_env) == [f"fleet-update-src args=[] FLEET_REPO={src} REPO_DIR=unset"]


def test_update_diverged_pull_fails_nothing_deployed(fleet_env):
    origin, src = _origin_and_src(fleet_env)
    for repo, name in ((origin, "UP.md"), (src, "LOCAL.md")):
        (repo / name).write_text("x\n")
        fleet_env.git("-C", str(repo), "add", name)
        fleet_env.git("-C", str(repo), "commit", "-q", "-m", name)
    r = fleet(fleet_env, src, "update")
    assert r.returncode == 1 and "git pull --ff-only failed" in r.stderr
    assert _src_runs(fleet_env) == []


def test_update_no_git_dir_fails(fleet_env):
    d = fleet_env.home / "notaclone"
    (d / "ops/scripts").mkdir(parents=True)
    (d / "AGENTS.md").write_text("x\n")
    (d / "ops/scripts/fleet-update.sh").write_text(ENV_LOGGER)
    clone = fleet_env.make_clone(fleet_env.tmp / "launcher" / "steadfaste-fleet", full=True)
    r = fleet(fleet_env, clone, "update", extra_env={"FLEET_REPO": str(d)})
    assert r.returncode == 1 and "is not a steadfaste-fleet clone" in r.stderr
    assert _src_runs(fleet_env) == []


@pytest.mark.parametrize("mode", ["--dry-run", "--status"])
def test_update_read_only_forward_skips_git_checks_and_records_nothing(fleet_env, mode):
    _, src = _origin_and_src(fleet_env)
    (src / "AGENTS.md").write_text("dirty is fine for a read-only run\n")
    r = fleet(fleet_env, src, "update", mode)
    assert r.returncode == 0, r.stderr[-2000:]
    assert _src_runs(fleet_env) == [f"fleet-update-src args=[{mode}] FLEET_REPO={src} REPO_DIR=unset"]
    assert not (fleet_env.deploy / "state" / "source-dir").exists()


def test_update_help_needs_no_resolution(fleet_env):
    clone = fleet_env.make_clone(fleet_env.home / "steadfaste-fleet", full=True)
    bad = {"FLEET_REPO": str(fleet_env.home / "invalid")}
    r = fleet(fleet_env, clone, "update", "--help", extra_env=bad)
    assert r.returncode == 0 and "Usage: fleet update" in r.stdout
    (fleet_env.deploy / "scripts").mkdir(parents=True)
    (fleet_env.deploy / "scripts" / "fleet-update.sh").write_text(
        '#!/bin/bash\necho "deployed-help FLEET_REPO=${FLEET_REPO:-unset} $*"\n')
    r = fleet(fleet_env, clone, "update", "--help", extra_env=bad)
    assert r.returncode == 0 and "deployed-help FLEET_REPO=unset --help" in r.stdout


# ── fleet doctor / unknown command / uninstall delegation ──────────────────

def test_doctor_runs_deployed_copy_passes_args_and_propagates_rc(fleet_env):
    clone = fleet_env.make_clone(fleet_env.home / "steadfaste-fleet", full=True)
    fleet_env.stub_doctor()
    r = fleet(fleet_env, clone, "doctor", "--json", "--quick",
              extra_env={"FLEET_STUB_DOCTOR_RC": "2"})
    assert r.returncode == 2
    assert "doctor --json --quick" in fleet_env.calls.read_text()


def test_unknown_command_exits_2(fleet_env):
    clone = fleet_env.make_clone(fleet_env.home / "steadfaste-fleet", full=True)
    r = fleet(fleet_env, clone, "no-such-command")
    assert r.returncode == 2 and "Unknown command: no-such-command" in r.stderr


def test_uninstall_delegates_without_resolving(fleet_env):
    clone = fleet_env.make_clone(fleet_env.home / "steadfaste-fleet", full=True)
    bad = {"FLEET_REPO": str(fleet_env.home / "invalid")}
    r = fleet(fleet_env, clone, "uninstall", "--help", extra_env=bad)
    assert r.returncode == 0 and "Usage: uninstall.sh" in r.stdout
    r = fleet(fleet_env, clone, "uninstall", "--purge", extra_env=bad)
    assert r.returncode == 2 and "--purge requires --all" in r.stderr


def test_fleet_py_has_the_commands():
    src = (REPO / "ops/scripts/fleet/fleet.py").read_text()
    for c in ('"install": cmd_install', '"update": cmd_update', '"uninstall": cmd_uninstall'):
        assert c in src
    assert '"--quiet"])' not in src, "fleet doctor must not force --quiet"
