"""The per-harness installers (plan X2/X3/I5 cron) and install-crons.sh."""
from __future__ import annotations

import json
import plistlib
import shutil

import pytest

from fleet_fixture import BASH32, INSTALL, REPO

SCRIPTS = REPO / "ops" / "scripts"
INSTALLERS = ["install-claude-mcp.sh", "install-codex-mcp.sh", "install-codex-governance.sh",
              "install-opencode-mcp.sh", "install-opencode-governance.sh",
              "install-kilo-governance.sh",
              "install-hermes-mcp.sh", "install-claude-governance.sh", "install-pi-mcp.sh",
              "install-pi-integration.sh", "install-score-hook.sh",
              "install-fleet-update-cron.sh"]
ALL = [INSTALL / n for n in INSTALLERS] + [SCRIPTS / "install-crons.sh"]
FLEET_NAMES = ["fleet-context", "agent-bus", "tasks", "executor", "loop-governance", "review"]
CLAUDE_HOOKS = ["skill-load-hook.py", "no-verify-hook.py", "session-store-hook.py",
                "write-gate-hook.py", "candor-hook.py"]


@pytest.mark.parametrize("interp", [i for i in ("bash", BASH32) if i])
@pytest.mark.parametrize("script", ALL, ids=lambda p: p.name)
def test_unknown_option_is_usage_exit_2(fleet_env, script, interp):
    before = fleet_env.snapshot()
    r = fleet_env.run([interp, script, "--definitely-not-an-option"])
    assert r.returncode == 2, (script.name, r.returncode, r.stdout, r.stderr)
    assert "usage" in (r.stdout + r.stderr).lower()
    assert fleet_env.snapshot() == before


def _servers(extra=None):
    d = {n: {"command": "/x/python3", "args": [f"/x/{n}.py"]} for n in FLEET_NAMES}
    d["my-own"] = {"command": "/usr/bin/true"}
    d.update(extra or {})
    return d


def _backups(path):
    return sorted(path.parent.glob(path.name + ".bak-fleet-remove-*"))


# ── X2 ──────────────────────────────────────────────────────────────────────

def test_claude_mcp_remove_without_cli_removes_file_entries(fleet_env):
    cj = fleet_env.home / ".claude.json"
    cj.write_text(json.dumps({"mcpServers": _servers(), "numStartups": 3}))
    r = fleet_env.run(["bash", INSTALL / "install-claude-mcp.sh", "--remove"])
    assert r.returncode == 0, r.stderr
    d = json.loads(cj.read_text())
    assert list(d["mcpServers"]) == ["my-own"] and d["numStartups"] == 3
    assert len(_backups(cj)) == 1
    assert json.loads(_backups(cj)[0].read_text())["mcpServers"].keys() >= set(FLEET_NAMES)


def test_claude_mcp_remove_with_cli_drives_it_then_sweeps(fleet_env):
    fleet_env.stub("claude")
    cj = fleet_env.home / ".claude.json"
    cj.write_text(json.dumps({"mcpServers": _servers()}))
    r = fleet_env.run(["bash", INSTALL / "install-claude-mcp.sh", "--remove"])
    assert r.returncode == 0, r.stderr
    calls = fleet_env.calls_of("claude")
    assert calls == [f"claude mcp remove --scope user {n}" for n in FLEET_NAMES]
    assert list(json.loads(cj.read_text())["mcpServers"]) == ["my-own"]


@pytest.mark.parametrize("script", ["install-claude-mcp.sh", "install-claude-governance.sh",
                                    "install-codex-mcp.sh", "install-opencode-mcp.sh",
                                    "install-codex-governance.sh",
                                    "install-opencode-governance.sh", "install-kilo-governance.sh",
                                    "install-pi-mcp.sh", "install-pi-integration.sh",
                                    "install-hermes-mcp.sh"])
def test_remove_with_harness_absent_exits_0_and_writes_nothing(fleet_env, script):
    before = fleet_env.snapshot()
    r = fleet_env.run(["bash", INSTALL / script, "--remove"])
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert fleet_env.snapshot() == before


def test_claude_governance_remove_takes_servers_and_its_hooks(fleet_env):
    cj = fleet_env.home / ".claude.json"
    cj.write_text(json.dumps({"mcpServers": _servers()}))
    st = fleet_env.home / ".claude" / "settings.json"
    st.parent.mkdir()
    ours = f"{fleet_env.deploy}/harnesses/claude-code/skill-load-hook.py"
    legacy = f"{fleet_env.home}/.hermes/hooks/no-verify-hook.py"
    st.write_text(json.dumps({
        "theme": "dark",
        "enabledMcpjsonServers": ["review", "user-srv"],
        "permissions": {"allow": ["mcp__review", "Bash(ls:*)"]},
        "hooks": {
            "PostToolUse": [{"matcher": "Read", "hooks": [{"type": "command", "command": f"py {ours}"}]},
                            {"matcher": "Edit", "hooks": [{"type": "command", "command": "my-hook.sh"}]}],
            "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": f"py {legacy} || exit 2"},
                                                          {"type": "command", "command": "mine.sh"}]}],
        }}))
    r = fleet_env.run(["bash", INSTALL / "install-claude-governance.sh", "--remove"])
    assert r.returncode == 0, r.stderr
    assert list(json.loads(cj.read_text())["mcpServers"]) == ["my-own"]
    d = json.loads(st.read_text())
    assert d["theme"] == "dark"
    assert d["enabledMcpjsonServers"] == ["user-srv"]
    assert d["permissions"]["allow"] == ["Bash(ls:*)"]
    assert d["hooks"] == {
        "PostToolUse": [{"matcher": "Edit", "hooks": [{"type": "command", "command": "my-hook.sh"}]}],
        "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "mine.sh"}]}]}
    assert _backups(st) and _backups(cj)


def test_claude_governance_add_is_idempotent(fleet_env):
    hooks = fleet_env.deploy / "harnesses" / "claude-code"
    hooks.mkdir(parents=True)
    for n in CLAUDE_HOOKS:
        shutil.copy2(REPO / "ops/install/harnesses/claude-code" / n, hooks / n)
    lib = fleet_env.deploy / "scripts" / "lib"
    lib.mkdir(parents=True)
    for n in ("git-hook-bypass.py", "session-store-guard.py", "write-gate.py"):
        shutil.copy2(REPO / "ops/scripts/lib" / n, lib / n)
    env = {"MCP_REPO_ROOT": str(fleet_env.tmp / "norepo")}
    # The installer runs only where Claude Code is present (claude_code_present):
    # an existing ~/.claude.json is one of the two signs of it.
    (fleet_env.home / ".claude.json").write_text("{}\n")
    r1 = fleet_env.run(["bash", INSTALL / "install-claude-governance.sh"], extra_env=env)
    assert r1.returncode == 0, r1.stdout + r1.stderr
    files = [fleet_env.home / ".claude.json", fleet_env.home / ".claude" / "settings.json"]
    first = [f.read_bytes() for f in files]
    r2 = fleet_env.run(["bash", INSTALL / "install-claude-governance.sh"], extra_env=env)
    assert r2.returncode == 0, r2.stderr
    assert [f.read_bytes() for f in files] == first, "a second run changes nothing"
    hooks_cfg = json.loads(files[1].read_text())["hooks"]
    assert len(hooks_cfg["PostToolUse"]) == 1 and len(hooks_cfg["PreToolUse"]) == 3
    assert len(hooks_cfg["Stop"]) == 1
    gate = [e for e in hooks_cfg["PreToolUse"] if "write-gate-hook.py" in e["hooks"][0]["command"]]
    assert len(gate) == 1 and gate[0]["hooks"][0]["command"].endswith("|| exit 2")
    check = fleet_env.run(["bash", INSTALL / "install-claude-governance.sh", "--check"])
    assert check.returncode == 0, check.stderr
    assert "write-gate-hook.py: " in check.stdout and "NOT registered" not in check.stdout
    # …and --remove takes every fleet entry back out.
    r3 = fleet_env.run(["bash", INSTALL / "install-claude-governance.sh", "--remove"])
    assert r3.returncode == 0, r3.stderr
    assert json.loads(files[0].read_text())["mcpServers"] == {}
    assert "hooks" not in json.loads(files[1].read_text())


def test_claude_hook_list_names_every_shipped_hook():
    """A new hook file must join CLAUDE_HOOKS, so the add/--remove tests here cover it."""
    shipped = {p.name for p in (REPO / "ops/install/harnesses/claude-code").glob("*-hook.py")}
    assert shipped == set(CLAUDE_HOOKS)


@pytest.mark.parametrize("name", CLAUDE_HOOKS)
def test_claude_governance_remove_leaves_no_fleet_hook_behind(fleet_env, name):
    """Known bad: session-store-hook.py was missing from the --remove list, so it stayed
    registered and, failing closed, outlived the fleet it belongs to."""
    st = fleet_env.home / ".claude" / "settings.json"
    st.parent.mkdir()
    mine = {"type": "command", "command": "mine.sh"}
    st.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
        {"type": "command",
         "command": f"py {fleet_env.deploy}/harnesses/claude-code/{name} || exit 2"}, mine]}]}}))
    r = fleet_env.run(["bash", INSTALL / "install-claude-governance.sh", "--remove"])
    assert r.returncode == 0, r.stderr
    assert json.loads(st.read_text())["hooks"]["PreToolUse"] == [{"matcher": "Bash", "hooks": [mine]}]
    check = fleet_env.run(["bash", INSTALL / "install-claude-governance.sh", "--check"])
    assert f"{name}: NOT registered" in check.stdout, check.stdout + check.stderr


def test_write_gate_hook_is_not_registered_without_its_core(fleet_env):
    """The hook fails closed: registered alone it would block every write on the host."""
    hooks = fleet_env.deploy / "harnesses" / "claude-code"
    hooks.mkdir(parents=True)
    shutil.copy2(REPO / "ops/install/harnesses/claude-code/write-gate-hook.py", hooks)
    (fleet_env.home / ".claude.json").write_text("{}\n")
    r = fleet_env.run(["bash", INSTALL / "install-claude-governance.sh"],
                      extra_env={"MCP_REPO_ROOT": str(fleet_env.tmp / "norepo")})
    assert "write-gate.py not deployed" in r.stdout, r.stdout + r.stderr
    st = fleet_env.home / ".claude" / "settings.json"
    assert not st.exists() or "write-gate-hook.py" not in st.read_text()


@pytest.mark.parametrize("shape", ["v1", "v2"])
def test_opencode_remove_both_shapes_without_cli(fleet_env, shape):
    cfg = fleet_env.home / ".config" / "opencode" / "opencode.json"
    cfg.parent.mkdir(parents=True)
    servers = _servers()
    data = {"$schema": "x", "mcp": servers if shape == "v1" else {"servers": servers}}
    cfg.write_text(json.dumps(data))
    r = fleet_env.run(["bash", INSTALL / "install-opencode-mcp.sh", "--remove"])
    assert r.returncode == 0, r.stderr
    d = json.loads(cfg.read_text())
    left = d["mcp"] if shape == "v1" else d["mcp"]["servers"]
    assert list(left) == ["my-own"] and d["$schema"] == "x"
    assert _backups(cfg)


def test_pi_mcp_remove_needs_no_mcp_interpreter(fleet_env):
    pj = fleet_env.home / ".pi" / "agent" / "mcp.json"
    pj.parent.mkdir(parents=True)
    pj.write_text(json.dumps({"mcpServers": _servers()}))
    r = fleet_env.run(["bash", INSTALL / "install-pi-mcp.sh", "--remove"])
    assert r.returncode == 0, r.stderr
    assert list(json.loads(pj.read_text())["mcpServers"]) == ["my-own"]


def test_pi_integration_remove_without_published_tree(fleet_env):
    st = fleet_env.home / ".pi" / "agent" / "settings.json"
    st.parent.mkdir(parents=True)
    ext = f"{fleet_env.home}/.steadfaste-fleet/harnesses/pi/extensions/fleet-context.ts"
    st.write_text(json.dumps({"extensions": [ext, "/mine.ts"], "skills": [], "packages": []}))
    r = fleet_env.run(["bash", INSTALL / "install-pi-integration.sh", "--remove"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert json.loads(st.read_text())["extensions"] == ["/mine.ts"]


def test_codex_remove_drives_the_cli_only(fleet_env):
    listing = json.dumps([{"name": "review"}, {"name": "tasks"}, {"name": "mine"}])
    fleet_env.stub("codex", f"[ \"$1 $2\" = 'mcp list' ] && echo '{listing}'")
    r = fleet_env.run(["bash", INSTALL / "install-codex-mcp.sh", "--remove"])
    assert r.returncode == 0, r.stderr
    removes = [c for c in fleet_env.calls_of("codex") if " remove " in c]
    assert removes == ["codex mcp remove tasks", "codex mcp remove review"]


# ── X3 / hermes ─────────────────────────────────────────────────────────────

def _jobs(env, names):
    jf = env.home / ".hermes" / "cron" / "jobs.json"
    jf.parent.mkdir(parents=True, exist_ok=True)
    jf.write_text(json.dumps({"jobs": [{"name": n, "id": i} for i, n in enumerate(names)]}))
    return jf


def test_install_crons_uninstall_without_hermes_edits_jobs_json(fleet_env):
    jf = _jobs(fleet_env, ["agent-swap-refresh", "local-mine", "fleet-bus-workday"])
    r = fleet_env.run(["bash", SCRIPTS / "install-crons.sh", "--uninstall"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert [j["name"] for j in json.loads(jf.read_text())["jobs"]] == ["local-mine"]
    assert list(jf.parent.glob("jobs.json.bak-fleet-uninstall-*"))


def test_install_crons_uninstall_dry_run_without_hermes_writes_nothing(fleet_env):
    _jobs(fleet_env, ["agent-swap-refresh", "local-mine"])
    before = fleet_env.snapshot()
    r = fleet_env.run(["bash", SCRIPTS / "install-crons.sh", "--uninstall", "--dry-run"])
    assert r.returncode == 0 and "Would remove cron: agent-swap-refresh" in r.stdout
    assert fleet_env.snapshot() == before


def test_hermes_remove_without_cli_removes_the_fleet_crons(fleet_env):
    jf = _jobs(fleet_env, ["agent-swap-refresh", "local-mine"])
    r = fleet_env.run(["bash", INSTALL / "install-hermes-mcp.sh", "--remove"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert [j["name"] for j in json.loads(jf.read_text())["jobs"]] == ["local-mine"]


def test_hermes_remove_with_cli_removes_registered_fleet_servers(fleet_env):
    fleet_env.stub("hermes", '[ "$1 $2" = "mcp list" ] && printf "  review  stdio\\n  mine  stdio\\n"')
    r = fleet_env.run(["bash", INSTALL / "install-hermes-mcp.sh", "--remove"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "hermes mcp remove review" in fleet_env.calls_of("hermes")
    assert not any("remove mine" in c for c in fleet_env.calls_of("hermes"))


# ── the update cron carries FLEET_REPO = the current record ────────────────

def _deployed_update(env):
    s = env.deploy / "scripts"
    s.mkdir(parents=True, exist_ok=True)
    (s / "fleet-update.sh").write_text("#!/bin/bash\n")


def test_update_cron_launchd_rewrites_fleet_repo(fleet_env):
    _deployed_update(fleet_env)
    x = fleet_env.make_clone(fleet_env.home / "x")
    y = fleet_env.make_clone(fleet_env.home / "y")
    st = fleet_env.deploy / "state"
    st.mkdir(parents=True)
    plist = fleet_env.home / "Library" / "LaunchAgents" / "com.fleet.update.plist"
    for rec in (x, y):
        (st / "source-dir").write_text(f"{rec}\n")
        r = fleet_env.run(["bash", INSTALL / "install-fleet-update-cron.sh"],
                          extra_env={"FLEET_OS": "Darwin"})
        assert r.returncode == 0, r.stdout + r.stderr
        env = plistlib.loads(plist.read_bytes())["EnvironmentVariables"]
        assert env["FLEET_REPO"] == str(rec)
    assert any(c.startswith("launchctl load") for c in fleet_env.calls_of("launchctl"))


def test_update_cron_crontab_line_is_rewritten_not_appended(fleet_env):
    _deployed_update(fleet_env)
    x = fleet_env.make_clone(fleet_env.home / "x")
    y = fleet_env.make_clone(fleet_env.home / "y")
    st = fleet_env.deploy / "state"
    st.mkdir(parents=True)
    fleet_env.crontab_file.write_text("5 * * * * /usr/bin/true # mine\n")
    for rec in (x, y):
        (st / "source-dir").write_text(f"{rec}\n")
        r = fleet_env.run(["bash", INSTALL / "install-fleet-update-cron.sh"],
                          extra_env={"FLEET_OS": "plan9"})
        assert r.returncode == 0, r.stdout + r.stderr
    lines = fleet_env.crontab_file.read_text().splitlines()
    ours = [l for l in lines if l.endswith("# fleet-update")]  # non-macOS job name
    assert len(ours) == 1 and f"FLEET_REPO='{y}' " in ours[0]
    assert "5 * * * * /usr/bin/true # mine" in lines
    r = fleet_env.run(["bash", INSTALL / "install-fleet-update-cron.sh", "--uninstall"],
                      extra_env={"FLEET_OS": "plan9"})
    assert fleet_env.crontab_file.read_text().splitlines() == ["5 * * * * /usr/bin/true # mine"]


def test_update_cron_refuses_an_invalid_record(fleet_env):
    _deployed_update(fleet_env)
    st = fleet_env.deploy / "state"
    st.mkdir(parents=True)
    (st / "source-dir").write_text(f"{fleet_env.home}/gone\n")
    r = fleet_env.run(["bash", INSTALL / "install-fleet-update-cron.sh"],
                      extra_env={"FLEET_OS": "plan9"})
    assert r.returncode != 0 and "fix or remove" in r.stderr
    assert not fleet_env.crontab_file.exists()


# ── impl review c11920 (installers) ─────────────────────────────────────────

@pytest.mark.parametrize("listing,why", [("__FAIL__", "failed"), ("not json", "cannot parse")])
def test_codex_remove_list_failure_is_an_error(fleet_env, listing, why):
    body = ('[ "$1 $2" = "mcp list" ] && exit 1' if listing == "__FAIL__"
            else f"[ \"$1 $2\" = 'mcp list' ] && echo '{listing}'")
    fleet_env.stub("codex", body)
    r = fleet_env.run(["bash", INSTALL / "install-codex-mcp.sh", "--remove"])
    assert r.returncode == 1 and why in r.stderr
    assert not any(" remove " in c for c in fleet_env.calls_of("codex"))


def test_codex_remove_failed_removal_exits_1(fleet_env):
    listing = json.dumps([{"name": "review"}])
    fleet_env.stub("codex", f"[ \"$1 $2\" = 'mcp list' ] && echo '{listing}' && exit 0\n"
                            '[ "$1 $2" = "mcp remove" ] && exit 1')
    r = fleet_env.run(["bash", INSTALL / "install-codex-mcp.sh", "--remove"])
    assert r.returncode == 1 and "codex mcp remove FAILED" in r.stderr


def test_hermes_remove_list_failure_and_failed_removal_exit_1(fleet_env):
    fleet_env.stub("hermes", '[ "$1 $2" = "mcp list" ] && exit 1')
    r = fleet_env.run(["bash", INSTALL / "install-hermes-mcp.sh", "--remove"])
    assert r.returncode == 1 and "mcp list' failed" in r.stderr
    fleet_env.stub("hermes", '[ "$1 $2" = "mcp list" ] && printf "  review  stdio\\n" && exit 0\n'
                             '[ "$1 $2" = "mcp remove" ] && exit 1')
    r = fleet_env.run(["bash", INSTALL / "install-hermes-mcp.sh", "--remove"])
    assert r.returncode == 1 and "hermes mcp remove FAILED" in r.stderr


def test_governance_remove_matches_shell_quoted_hook_under_a_spaced_home(fleet_env):
    home = fleet_env.tmp / "h o"
    home.mkdir()
    nv = f"{home}/.steadfaste-fleet/harnesses/claude-code/no-verify-hook.py"
    quoted = "/x/py " + nv.replace(" ", "\\ ") + " || exit 2"
    st = home / ".claude" / "settings.json"
    st.parent.mkdir()
    st.write_text(json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
        {"type": "command", "command": quoted}, {"type": "command", "command": "mine.sh"}]}]}}))
    # FLEET_DEPLOY_HOME points elsewhere at remove time: the default dir is still covered.
    r = fleet_env.run(["bash", INSTALL / "install-claude-governance.sh", "--remove"],
                      extra_env={"HOME": str(home), "FLEET_DEPLOY_HOME": str(fleet_env.tmp / "other")})
    assert r.returncode == 0, r.stderr
    hooks = json.loads(st.read_text())["hooks"]["PreToolUse"][0]["hooks"]
    assert hooks == [{"type": "command", "command": "mine.sh"}]


def test_jobs_json_keeps_its_mode_and_its_symlink(fleet_env):
    real = fleet_env.home / "dotfiles" / "jobs.json"
    real.parent.mkdir()
    real.write_text(json.dumps({"jobs": [{"name": "agent-swap-refresh"}, {"name": "mine"}]}))
    real.chmod(0o600)
    link = fleet_env.home / ".hermes" / "cron" / "jobs.json"
    link.parent.mkdir(parents=True)
    link.symlink_to(real)
    r = fleet_env.run(["bash", SCRIPTS / "install-crons.sh", "--uninstall"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert link.is_symlink(), "the user's link survives"
    assert [j["name"] for j in json.loads(real.read_text())["jobs"]] == ["mine"]
    assert (real.stat().st_mode & 0o777) == 0o600


def test_symlinked_claude_json_stays_a_link_and_backups_never_collide(fleet_env):
    real = fleet_env.home / "dotfiles" / "claude.json"
    real.parent.mkdir()
    real.write_text(json.dumps({"mcpServers": _servers()}))
    real.chmod(0o600)
    cj = fleet_env.home / ".claude.json"
    cj.symlink_to(real)
    r = fleet_env.run(["bash", INSTALL / "install-claude-mcp.sh", "--remove"])
    assert r.returncode == 0, r.stderr
    assert cj.is_symlink() and list(json.loads(real.read_text())["mcpServers"]) == ["my-own"]
    assert (real.stat().st_mode & 0o777) == 0o600
    # a second changing removal in the same second keeps BOTH backups
    real.write_text(json.dumps({"mcpServers": _servers()}))
    assert fleet_env.run(["bash", INSTALL / "install-claude-mcp.sh", "--remove"]).returncode == 0
    assert len(_backups(real)) == 2


@pytest.mark.parametrize("doc", ["[]", '{"mcpServers": []}', '"x"'])
def test_pi_verify_rejects_non_object_shapes_without_a_traceback(fleet_env, doc):
    pj = fleet_env.home / ".pi" / "agent" / "mcp.json"
    pj.parent.mkdir(parents=True)
    pj.write_text(doc)
    r = fleet_env.run(["bash", INSTALL / "install-pi-mcp.sh", "--verify"])
    assert r.returncode == 1 and "NOT wired" in r.stdout
    assert "Traceback" not in r.stderr


def test_opencode_check_exits_0_verify_exits_1_when_unwired(fleet_env):
    fleet_env.stub("opencode", 'echo 1.0.0')
    cfg = fleet_env.home / ".config" / "opencode" / "opencode.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text("{}")
    r = fleet_env.run(["bash", INSTALL / "install-opencode-mcp.sh", "--check"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "STATUS: unwired" in r.stdout
    r = fleet_env.run(["bash", INSTALL / "install-opencode-mcp.sh", "--verify"])
    assert r.returncode == 1


@pytest.mark.parametrize("bad", ["a%b", "a&b", "a'b"])
def test_update_cron_refuses_a_path_its_formats_cannot_carry(fleet_env, bad):
    _deployed_update(fleet_env)
    clone = fleet_env.make_clone(fleet_env.home / bad)
    st = fleet_env.deploy / "state"
    st.mkdir(parents=True)
    (st / "source-dir").write_text(f"{clone}\n")
    r = fleet_env.run(["bash", INSTALL / "install-fleet-update-cron.sh"],
                      extra_env={"FLEET_OS": "plan9"})
    assert r.returncode != 0 and "cannot carry" in r.stdout + r.stderr
    assert not fleet_env.crontab_file.exists()
