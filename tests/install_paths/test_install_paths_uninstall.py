"""uninstall.sh (plan X1–X7): the mode matrix, --dry-run, X2 entries, X3 Hermes crons,
X4 git hooks, X5 exact unit names, the X6 purge guard and X7's Hermes-side lines.

Each scenario starts from an install made through the fixture (stub deploy, stub harness
CLIs, `fleet install`), then uninstalls with the clone's own uninstall.sh.
"""
from __future__ import annotations

import json
import subprocess
import sys

import pytest

from fleet_fixture import FLEET_HOOK_TEXT, BASH32, REPO, macos_launchd, needs_bash32

UN_REL = "ops/scripts/install/uninstall.sh"
UNINSTALL = REPO / UN_REL


def fleet(env, clone, *args, **kw):
    return env.run(["bash", clone / "ops/scripts/fleet/bin/fleet", *args], timeout=600, **kw)


def un(env, clone, *args, **kw):
    return env.run(["bash", clone / UN_REL, *args], timeout=600, **kw)


def install(env, *, harnesses=("claude",), check=True, before=None):
    clone = env.make_clone(env.home / "steadfaste-fleet", full=True)
    env.stub_deploy(clone)
    assert env.run(["bash", clone / "ops/scripts/fleet-update.sh"]).returncode == 0
    r = env.run(["bash", clone / "ops/scripts/install/paths.inc.sh", "resolve", "cli",
                 "--write=force"], extra_env={"FLEET_REPO": str(clone)})
    assert r.returncode == 0, r.stderr
    (env.deploy / "scripts" / "pre-commit-score").write_text(FLEET_HOOK_TEXT)
    for h in harnesses:
        env.stub(h)
    if before:
        before()
    cj = env.home / ".claude.json"
    cj.write_text(json.dumps({"mcpServers": {"mine": {"command": "my-own-server"}}}))
    r = fleet(env, clone, "install")
    if check:
        assert r.returncode == 0, (r.stdout[-3000:], r.stderr[-3000:])
    return clone


def claude_servers(env):
    return set(json.loads((env.home / ".claude.json").read_text()).get("mcpServers", {}))


def global_hp(env):
    return env.run(["git", "config", "--global", "core.hooksPath"]).stdout.strip()


PLIST = "Library/LaunchAgents/com.fleet.update.plist"


# The install is the same for most scenarios here, so it is built once and each test gets
# a restored copy (fleet_fixture.prepared_env). A test that prepares the host BEFORE the
# install (a repo under the scan root) still installs for itself.

@pytest.fixture
def installed(prepared_env):
    """(env, clone): a host as `install(env)` leaves it."""
    return prepared_env("uninstall-claude", install)


@pytest.fixture
def installed_no_harness(prepared_env):
    return prepared_env("uninstall-no-harness", lambda env: install(env, harnesses=()))


@pytest.fixture
def installed_three_harnesses(prepared_env):
    return prepared_env("uninstall-three-harnesses", lambda env: install(
        env, harnesses=("claude", "codex", "hermes"), check=False))


def test_a_prepared_install_is_restored_for_every_test(prepared_env):
    """What one test does to the shared install must not reach the next test."""
    env, clone = prepared_env("uninstall-claude", install)
    before = env.snapshot(env.tmp)
    assert (env.deploy / ".steadfaste-deploy").is_file() and (clone / ".git").is_dir()
    assert global_hp(env) == str(env.deploy / "hooks")
    assert un(env, clone, "--all", "--purge", "--yes").returncode == 0
    (env.home / "left-behind").write_text("x\n")
    env.gitconfig.write_text("")
    assert not (env.deploy / ".steadfaste-deploy").exists(), "the shared install really was taken apart"
    again, clone2 = prepared_env("uninstall-claude", install)
    assert (again.tmp, clone2) == (env.tmp, clone), "restored at the same path"
    assert again.snapshot(again.tmp) == before


# ── usage ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("args,msg", [(["--purge"], "--purge requires --all"),
                                      (["--bogus"], "unknown option: --bogus"),
                                      (["codex", "--all"], "not both"),
                                      (["Bad_Name"], "invalid harness name")])
def test_usage_errors_exit_2(fleet_env, args, msg):
    before = fleet_env.snapshot()
    r = fleet_env.run(["bash", UNINSTALL, *args])
    assert r.returncode == 2 and msg in r.stderr
    assert fleet_env.snapshot() == before


def test_unknown_harness_exit_2_nothing_changed(installed):
    fleet_env, clone = installed
    before = fleet_env.snapshot()
    r = un(fleet_env, clone, "no-such-harness")
    assert r.returncode == 2 and "unknown harness" in r.stderr
    assert fleet_env.snapshot() == before


# ── X1 rows ─────────────────────────────────────────────────────────────────

@macos_launchd
def test_row_named_harness(installed):
    fleet_env, clone = installed
    assert "loop-governance" in claude_servers(fleet_env)
    r = un(fleet_env, clone, "claude-code")
    assert r.returncode == 0, (r.stdout[-2000:], r.stderr[-2000:])
    servers = claude_servers(fleet_env)
    assert "fleet-context" not in servers and "loop-governance" not in servers
    assert "mine" in servers, "user entries are untouched (X2)"
    assert any("mcp remove" in c for c in fleet_env.calls_of("claude")), "CLI step ran"
    assert (fleet_env.deploy / "state/harness-optout/claude-code").is_file()
    assert (fleet_env.home / PLIST).is_file(), "update job kept"
    assert global_hp(fleet_env) == str(fleet_env.deploy / "hooks"), "hooks kept"
    assert fleet_env.deploy.is_dir()


def test_row_no_flag(installed):
    fleet_env, clone = installed
    gw = fleet_env.home / "Library/LaunchAgents/com.hermes.fleet-gateway.plist"
    gw.parent.mkdir(parents=True, exist_ok=True)
    gw.write_text("<plist/>\n")
    r = un(fleet_env, clone)
    assert r.returncode == 0, (r.stdout[-2000:], r.stderr[-2000:])
    assert claude_servers(fleet_env) == {"mine"}
    assert not (fleet_env.deploy / "state/harness-optout").exists(), "no opt-out written"
    assert not (fleet_env.home / PLIST).exists(), "update job removed"
    assert global_hp(fleet_env) == "", "fleet global hooksPath unset"
    assert gw.is_file(), "units kept without --all"
    assert fleet_env.deploy.is_dir()
    assert "for a repo outside those roots run: git -C <repo> config --local --unset core.hooksPath" in r.stdout
    assert str(fleet_env.scan_root) in r.stdout


def test_row_all_removes_exact_units_only(installed):
    fleet_env, clone = installed
    la = fleet_env.home / "Library/LaunchAgents"
    la.mkdir(parents=True, exist_ok=True)
    ud = fleet_env.home / ".config/systemd/user"
    ud.mkdir(parents=True, exist_ok=True)
    ours = [la / "com.hermes.fleet-gateway.plist", la / "com.hermes.fleet-gateway-testagent.plist",
            la / "com.hermes.fleet-dashboard.plist", ud / "fleet-dashboard.service",
            ud / "hermes-cortex-dashboard.service", ud / "fleet-gateway-testagent.service",
            # the names after the service rename
            la / "com.fleet.gateway.plist", la / "com.fleet.gateway-testagent.plist",
            la / "com.fleet.dashboard.plist"]
    other = [la / "com.hermes.fleet-gateway-someoneelse.plist", ud / "fleet-gateway-other.service",
             la / "com.fleet.gateway-someoneelse.plist"]
    for f in ours + other:
        f.write_text("x\n")
    r = un(fleet_env, clone, "--all")
    assert r.returncode == 0, (r.stdout[-2000:], r.stderr[-2000:])
    assert [f for f in ours if f.exists()] == []
    assert all(f.exists() for f in other)
    assert "kept (not one of this host's exact fleet unit names)" in r.stdout
    if sys.platform == "darwin":   # launchd is the macOS unit manager
        assert any("unload" in c for c in fleet_env.calls_of("launchctl"))
    assert fleet_env.calls_of("sudo") == []
    assert fleet_env.deploy.is_dir()


def test_row_all_purge_deletes_deploy_last_and_names_the_hermes_key(installed):
    fleet_env, clone = installed
    d = fleet_env.deploy
    (d / "data").mkdir()
    (d / "data/loop-governance.db").write_text("db\n")
    (d / "logs").mkdir()
    (d / "gateway-testagent.yaml").write_text("x\n")
    (d / "plugins/mycortex-command").mkdir(parents=True)
    hermes_cfg = fleet_env.home / ".hermes/config.yaml"
    hermes_cfg.parent.mkdir()
    hermes_cfg.write_text("plugins:\n  enabled:\n    - mycortex-command\n")
    (fleet_env.home / ".hermes/SOUL.md").write_text("me\n")
    r = un(fleet_env, clone, "--all", "--purge", "--yes")
    assert r.returncode == 0, (r.stdout[-2000:], r.stderr[-2000:])
    assert not d.exists() and not (d / "plugins/mycortex-command").exists()
    assert hermes_cfg.read_text() == "plugins:\n  enabled:\n    - mycortex-command\n"
    for p in ("data/loop-governance.db", "state", "gateway-testagent.yaml", "logs"):
        assert f"{d}/{p}" in r.stdout
    assert f"kept (Hermes's own runtime; remove by hand if unwanted): {fleet_env.home}/.hermes/SOUL.md" in r.stdout
    last = r.stdout.rstrip().splitlines()[-1]
    assert last.startswith(f"{hermes_cfg} still enables mycortex-command")
    assert '"- mycortex-command" entry under plugins: enabled:' in last
    assert clone.is_dir() and (clone / ".git").is_dir(), "the source dir is never deleted"


@pytest.mark.parametrize("mode", [["claude-code"], [], ["--all"], ["--all", "--purge"]])
def test_dry_run_changes_nothing(installed, mode):
    fleet_env, clone = installed
    before = fleet_env.snapshot()
    hp = global_hp(fleet_env)
    r = un(fleet_env, clone, *mode, "--dry-run")
    assert r.returncode == 0, (r.stdout[-2000:], r.stderr[-2000:])
    assert "would:" in r.stdout
    assert fleet_env.snapshot() == before and global_hp(fleet_env) == hp
    if "--purge" in mode:
        assert f"--purge deletes {fleet_env.deploy}" in r.stdout


@needs_bash32
@pytest.mark.parametrize("mode", [["claude-code"], [], ["--all"], ["--all", "--purge"]])
def test_dry_run_under_bash32(installed, mode):
    fleet_env, clone = installed
    before = fleet_env.snapshot()
    r = fleet_env.run([BASH32, clone / UN_REL, *mode, "--dry-run"], timeout=600)
    assert r.returncode == 0, r.stderr[-2000:]
    assert fleet_env.snapshot() == before


# ── X3 Hermes crons ─────────────────────────────────────────────────────────

def _jobs(env):
    jf = env.home / ".hermes/cron/jobs.json"
    jf.parent.mkdir(parents=True, exist_ok=True)
    jf.write_text(json.dumps({"jobs": [{"name": "agent-mycortex-sync"},
                                        {"name": "my-own-job"}]}))
    return jf


def test_named_hermes_removes_hermes_crons_without_the_cli(installed_no_harness):
    fleet_env, clone = installed_no_harness
    jf = _jobs(fleet_env)
    r = un(fleet_env, clone, "hermes")
    assert r.returncode == 0, (r.stdout[-2000:], r.stderr[-2000:])
    names = [j["name"] for j in json.loads(jf.read_text())["jobs"]]
    assert names == ["my-own-job"]
    assert (fleet_env.deploy / "state/harness-optout/hermes").is_file()


def test_no_flag_removes_hermes_crons_present_on_disk(installed_no_harness):
    fleet_env, clone = installed_no_harness
    jf = _jobs(fleet_env)
    assert un(fleet_env, clone).returncode == 0
    assert [j["name"] for j in json.loads(jf.read_text())["jobs"]] == ["my-own-job"]


# ── X4 git hooks ────────────────────────────────────────────────────────────

def _repo_with_pin(env, path, *, worktree=False):
    if worktree:
        main = env.make_clone(path.parent / (path.name + "-main"))
        env.git("-C", str(main), "worktree", "add", "-q", str(path))
        hooks = main / ".git" / "hooks"
    else:
        env.git("init", "-q", str(path))
        hooks = path / ".git" / "hooks"
    (hooks / "pre-commit").write_text(FLEET_HOOK_TEXT)
    (hooks / "post-receive").write_text("#!/bin/sh\necho foreign\n")
    env.git("-C", str(path), "config", "--local", "core.hooksPath", str(hooks))
    return hooks


@pytest.mark.parametrize("where", ["scan", "worktree", "default-clone"])
def test_fleet_hooks_and_local_pin_removed_foreign_kept(fleet_env, where, request):
    made = {}
    if where == "scan":
        repo = fleet_env.scan_root / "proj"
        made["hooks"] = _repo_with_pin(fleet_env, repo)
    elif where == "worktree":
        repo = fleet_env.scan_root / "wt"
        made["hooks"] = _repo_with_pin(fleet_env, repo, worktree=True)
    if where == "default-clone":   # nothing precedes the install: the shared one serves
        fleet_env, clone = request.getfixturevalue("installed")
    else:
        clone = install(fleet_env)
    hooks = made.get("hooks")
    if where == "default-clone":   # outside the scan roots: the default clone itself
        repo = clone
        hooks = clone / ".git" / "hooks"
        (hooks / "pre-commit").write_text(FLEET_HOOK_TEXT)
        (hooks / "post-receive").write_text("#!/bin/sh\necho foreign\n")
        fleet_env.git("-C", str(repo), "config", "--local", "core.hooksPath", str(hooks))
    r = un(fleet_env, clone)
    assert r.returncode == 0, (r.stdout[-2000:], r.stderr[-2000:])
    assert not (hooks / "pre-commit").exists()
    assert (hooks / "post-receive").exists()
    r2 = fleet_env.run(["git", "-C", str(repo), "config", "--local", "core.hooksPath"])
    assert r2.stdout.strip() == "", "local hooksPath unset once no global remains"


@pytest.mark.parametrize("value,kept", [
    ("ssh -o ServerAliveInterval=30 -o ServerAliveCountMax=40", False), ("ssh -i /k", True)])
def test_push_keepalive_removed_but_a_persons_ssh_command_kept(installed, value, kept):
    fleet_env, clone = installed
    fleet_env.git("-C", str(clone), "config", "--local", "core.sshCommand", value)
    r = un(fleet_env, clone)
    assert r.returncode == 0, (r.stdout[-2000:], r.stderr[-2000:])
    left = fleet_env.run(["git", "-C", str(clone), "config", "--local", "core.sshCommand"])
    assert left.stdout.strip() == (value if kept else "")


def test_foreign_global_hookspath_and_its_local_pins_are_kept(fleet_env):
    repo = fleet_env.scan_root / "proj"
    hooks = _repo_with_pin(fleet_env, repo)
    clone = install(fleet_env)
    mine = fleet_env.tmp / "my-hooks"
    mine.mkdir()
    fleet_env.git("config", "--global", "core.hooksPath", str(mine))
    r = un(fleet_env, clone)
    assert r.returncode == 0, r.stderr[-2000:]
    assert global_hp(fleet_env) == str(mine)
    assert fleet_env.run(["git", "-C", str(repo), "config", "--local",
                          "core.hooksPath"]).stdout.strip() == str(hooks)


# ── X6 purge guard ──────────────────────────────────────────────────────────

def _purge(env, clone, *extra, **kw):
    return un(env, clone, "--all", "--purge", "--yes", *extra, **kw)


def test_guard_deploy_is_home_refused(installed):
    fleet_env, clone = installed
    r = _purge(fleet_env, clone, extra_env={"FLEET_DEPLOY_HOME": str(fleet_env.home)})
    assert r.returncode == 1
    assert f"FLEET_DEPLOY_HOME points at {fleet_env.home}; set it to the deploy dir" in r.stderr
    assert fleet_env.home.is_dir() and clone.is_dir()


@pytest.mark.parametrize("deploy", ["/", "HOME_PARENT"])
def test_guard_root_or_home_ancestor_refused_via_stub(fleet_env, deploy):
    target = str(fleet_env.home.parent) if deploy == "HOME_PARENT" else "/"
    r = fleet_env.bash(f'set -euo pipefail; . "{UNINSTALL}"; '
                       f'fleet_deploy_dir() {{ printf "%s" "{target}"; }}; _un_purge_guard')
    assert r.returncode == 1
    assert f"FLEET_DEPLOY_HOME points at {target}; set it to the deploy dir" in r.stderr


def test_guard_missing_sentinel_refused_nothing_deleted(installed):
    fleet_env, clone = installed
    (fleet_env.deploy / ".steadfaste-deploy").unlink()
    before = fleet_env.snapshot()
    r = _purge(fleet_env, clone)
    assert r.returncode == 1
    assert (f"{fleet_env.deploy} has no .steadfaste-deploy sentinel — run `fleet update` once "
            f"to write it, or remove {fleet_env.deploy} manually") in r.stderr
    assert fleet_env.snapshot() == before


@pytest.mark.parametrize("case", ["fleet_repo_relative", "record_inside_deploy",
                                  "fleet_repo_not_clone", "record_not_clone"])
def test_guard_recorded_candidates(installed, case):
    fleet_env, clone = installed
    rec = fleet_env.deploy / "state" / "source-dir"
    extra = {}
    if case == "fleet_repo_relative":
        extra["FLEET_REPO"] = "rel/clone"
        fix = "unset FLEET_REPO"
    elif case == "record_inside_deploy":
        rec.write_text(f"{fleet_env.deploy / 'sub'}\n")
        fix = f"fix or remove {rec}, then rerun"
    elif case == "fleet_repo_not_clone":
        d = fleet_env.home / "plain"
        d.mkdir()
        extra["FLEET_REPO"] = str(d)
        fix = "unset FLEET_REPO"
    else:
        d = fleet_env.home / "plain"
        d.mkdir()
        rec.write_text(f"{d}\n")
        fix = f"fix or remove {rec}, then rerun"
    before = fleet_env.snapshot()
    r = _purge(fleet_env, clone, extra_env=extra)
    assert r.returncode == 1 and "REFUSED" in r.stderr and fix in r.stderr, r.stderr
    assert fleet_env.snapshot() == before


def test_guard_absent_recorded_candidates_proceed(installed):
    fleet_env, clone = installed
    (fleet_env.deploy / "state" / "source-dir").write_text(f"{fleet_env.home / 'gone'}\n")
    r = _purge(fleet_env, clone)
    assert r.returncode == 0, r.stderr[-2000:]
    assert not fleet_env.deploy.exists()


def test_guard_deploy_inside_default_clone_refused(installed):
    fleet_env, clone = installed
    (clone / ".deploy").mkdir()
    (clone / ".deploy" / ".steadfaste-deploy").write_text("x\n")
    r = _purge(fleet_env, clone, extra_env={"FLEET_DEPLOY_HOME": str(clone / ".deploy")})
    assert r.returncode == 1 and "overlaps the deploy dir" in r.stderr
    assert clone.is_dir()


def test_guard_real_clone_inside_custom_deploy_dir_refused(installed):
    fleet_env, _ = installed
    inner = fleet_env.make_clone(fleet_env.deploy / "x" / "steadfaste-fleet", full=True)
    before = fleet_env.snapshot()
    r = _purge(fleet_env, inner)
    assert r.returncode == 1
    assert f"a steadfaste-fleet clone lives inside the deploy dir: {inner}" in r.stderr
    assert fleet_env.snapshot() == before


def test_confirmation_needs_tty_or_yes_assume_yes_never_bypasses(installed):
    fleet_env, clone = installed
    before = fleet_env.snapshot()
    r = un(fleet_env, clone, "--all", "--purge",
           extra_env={"FLEET_ASSUME_YES": "1", "FLEET_TTY": str(fleet_env.tmp / "no-tty")})
    assert r.returncode == 1 and "nothing was deleted" in r.stderr
    assert fleet_env.snapshot() == before
    no = fleet_env.tmp / "tty-no"
    no.write_text("no\n")
    r = un(fleet_env, clone, "--all", "--purge", extra_env={"FLEET_TTY": str(no)})
    assert r.returncode == 1 and fleet_env.deploy.is_dir()
    yes = fleet_env.tmp / "tty-yes"
    yes.write_text("purge\n")
    r = un(fleet_env, clone, "--all", "--purge", extra_env={"FLEET_TTY": str(yes)})
    assert r.returncode == 0, r.stderr[-2000:]
    assert not fleet_env.deploy.exists()


# ── X1 reconnect ────────────────────────────────────────────────────────────

def _cron_stand_in(env, clone):
    """The update job's harness loop wires exactly harness_allowed() — the predicate
    `fleet install` (no arg) applies; a real fleet-update.sh write run cannot reach its
    harness loop inside the fixture (it deploys to system paths)."""
    return fleet(env, clone, "install")


@macos_launchd
def test_reconnect_restores_host_and_every_allowed_harness(installed_three_harnesses):
    # codex's adapter needs a real `codex mcp` JSON surface, so its wiring may fail
    # here; what is asserted is WHICH harnesses the allowed-gate sends to wiring.
    fleet_env, clone = installed_three_harnesses
    assert un(fleet_env, clone).returncode == 0
    assert not (fleet_env.home / PLIST).exists()
    fleet_env.calls.write_text("")
    r = fleet(fleet_env, clone, "install", "claude-code")
    assert (fleet_env.home / PLIST).is_file(), "any `fleet install` form restores the update job"
    assert "── Hermes crons" in r.stdout and "skipped — hermes" not in r.stdout.split("── Hermes crons")[1]
    r = _cron_stand_in(fleet_env, clone)
    for h in ("claude-code", "codex", "hermes"):
        assert f"── {h} (" in r.stdout, h


def test_reconnect_respects_opt_outs(installed_three_harnesses):
    # codex's adapter needs a real `codex mcp` JSON surface, so its wiring may fail
    # here; what is asserted is WHICH harnesses the allowed-gate sends to wiring.
    fleet_env, clone = installed_three_harnesses
    assert un(fleet_env, clone, "codex", "hermes").returncode == 0
    assert un(fleet_env, clone).returncode == 0
    r = fleet(fleet_env, clone, "install", "claude-code")
    assert "skipped — hermes is not allowed" in r.stdout
    r = _cron_stand_in(fleet_env, clone)
    assert "── claude-code (" in r.stdout
    assert "── codex (" not in r.stdout and "── hermes (" not in r.stdout
    assert "skipped — hermes is not allowed" in r.stdout


def test_uninstall_sh_is_deployed():
    src = (REPO / "ops/scripts/fleet-update.sh").read_text()
    assert 'register "ops/scripts/install/uninstall.sh"' in src
    assert subprocess.run(["bash", "-n", str(UNINSTALL)]).returncode == 0


# ── impl review c11920 follow-ups ───────────────────────────────────────────

def test_lookalike_user_hook_kept_fleet_hook_removed(fleet_env):
    repo = fleet_env.scan_root / "proj"
    hooks = _repo_with_pin(fleet_env, repo)          # pre-commit = a fleet copy
    user = "#!/bin/sh\n# Git pre-push hook for my lint step\nexit 0\n"
    (hooks / "pre-push").write_text(user)
    clone = install(fleet_env)
    r = un(fleet_env, clone)
    assert r.returncode == 0, (r.stdout[-2000:], r.stderr[-2000:])
    assert not (hooks / "pre-commit").exists(), "the fleet copy is removed"
    assert (hooks / "pre-push").read_text() == user, "a lookalike user hook is never deleted"


def test_purge_keeps_the_deploy_dir_when_a_step_failed(installed):
    fleet_env, clone = installed
    (fleet_env.home / ".claude.json").write_text("{ not json")   # claude --remove fails
    r = un(fleet_env, clone, "--all", "--purge", "--yes")
    assert r.returncode == 1
    assert fleet_env.deploy.is_dir(), "deploy dir kept for the retry"
    assert "deploy dir KEPT" in r.stderr
    assert "would: delete the deploy dir" not in r.stdout


def test_unit_file_kept_when_the_service_is_still_active(installed):
    fleet_env, clone = installed
    ud = fleet_env.home / ".config/systemd/user"
    ud.mkdir(parents=True, exist_ok=True)
    unit = ud / "fleet-dashboard.service"
    unit.write_text("x\n")
    fleet_env.stub("systemctl", "exit 0")             # is-active → 0: still running
    r = un(fleet_env, clone, "--all")
    assert r.returncode == 1
    assert unit.is_file(), "the unit file stays while its service runs"
    assert "still active after stop" in r.stderr


def test_invalid_agent_name_skips_per_agent_units(installed):
    fleet_env, clone = installed
    ud = fleet_env.home / ".config/systemd/user"
    ud.mkdir(parents=True, exist_ok=True)
    victim = ud / "fleet-gateway-x.service"
    victim.write_text("x\n")
    r = un(fleet_env, clone, "--all", extra_env={"AGENT_NAME": "x fleet-gateway-x"})
    assert "not a valid unit-name component" in r.stderr
    assert victim.is_file()


def test_registry_register_basenames_are_unique():
    """uninstall.sh's deploy-dir fallback finds a register script by basename; two
    harnesses sharing one would make it run the wrong script."""
    import yaml
    reg = yaml.safe_load((REPO / "ops/install/harnesses/registry.yaml").read_text())
    seen = {}
    for h in reg["harnesses"]:
        for cap in (h.get("capabilities") or {}).values():
            s = cap.get("register") if isinstance(cap, dict) else None
            if not isinstance(s, str) or not s.strip().startswith("ops/"):
                continue
            base = s.strip().rsplit("/", 1)[-1]
            assert seen.setdefault(base, s.strip()) == s.strip(), (base, seen[base], s)
