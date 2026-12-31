"""The Claude usage defaults are MANDATORY fleet-wide (operator 2026-12-09, task_event #472), and
Claude governance runs IF Claude Code is installed (operator, same day): fleet-update deploys
both installers and RUNS install-claude-governance.sh on every update; it no-ops without Claude
and otherwise applies the usage defaults through install-claude-usage-defaults.sh.

Hosts are modelled the way they really look, never with a force flag or a PATH trick:
  * Claude installed = the native installer's ~/.local/bin/claude (found even on the minimal
    launchd/systemd/cron PATH fleet-update runs under), or ~/.claude.json;
  * the interpreter is injected through PYTHON (resolve_python honours it), so the tests
    behave the same on macOS, a Linux host with /usr/bin/python3 and a python:3.x image;
  * MCP_CLI_FALLBACK_DIRS="" so a developer machine with Claude in /opt/homebrew/bin or
    /usr/local/bin cannot turn a "no Claude" case into a Claude host.
"""
import json
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
INSTALL = REPO / "ops" / "scripts" / "install"
SCRIPT = INSTALL / "install-claude-usage-defaults.sh"
GOV = INSTALL / "install-claude-governance.sh"
UPDATE = REPO / "ops" / "scripts" / "fleet-update.sh"
MINIMAL_PATH = "/usr/bin:/bin"  # what a systemd unit / cron job gives fleet-update

needs_no_system_claude = pytest.mark.skipif(
    shutil.which("claude", path=MINIMAL_PATH) is not None,
    reason="this machine has claude in /usr/bin or /bin, so a Claude-less host cannot be modelled")


def _env(home):
    return {"HOME": str(home), "PATH": MINIMAL_PATH, "PYTHON": sys.executable,
            "MCP_CLI_FALLBACK_DIRS": ""}


def _claude_host(home):
    """Claude Code as the native installer lays it out — not on the minimal PATH."""
    b = home / ".local" / "bin"
    b.mkdir(parents=True)
    (b / "claude").write_text("#!/bin/sh\nexit 0\n")
    (b / "claude").chmod(0o755)
    return home


def _run(script, home, *args):
    return subprocess.run(["/bin/bash", str(script), *args], env=_env(home),
                          capture_output=True, text=True)


def _settings(home):
    return home / ".claude" / "settings.json"


# ── wiring ────────────────────────────────────────────────────────────────────
def test_fleet_update_deploys_both_and_runs_governance_every_update():
    text = " ".join(UPDATE.read_text().split())
    for name in ("install-claude-usage-defaults.sh", "install-claude-governance.sh",
                 "mcp-surface.inc.sh"):
        assert (f'register "ops/scripts/install/{name}"'
                f' "${{FLEET_DEPLOY_HOME}}/scripts/{name}"') in text, name
    loop = text[text.index("for _harness_pair in"):]
    loop = loop[:loop.index("; do")]
    # each token is <harness>:<installer>
    installers = [t.split(":")[-1] for t in loop.split()]
    assert "install-claude-governance.sh" in installers
    assert "install-claude-usage-defaults.sh" not in installers  # run once, via governance
    assert ('register "ops/scripts/lib/claude_settings.py"'
            ' "${FLEET_DEPLOY_HOME}/scripts/lib/claude_settings.py"') in text


def test_the_deployed_layout_works(tmp_path):
    """Deployed, the installers sit in ~/.steadfaste-fleet/scripts and the settings module in
    scripts/lib — not the repo's install/ + lib/ siblings. Run from exactly that layout."""
    import shutil
    scripts = tmp_path / "deploy" / "scripts"
    (scripts / "lib").mkdir(parents=True)
    for name in ("install-claude-usage-defaults.sh", "mcp-surface.inc.sh"):
        shutil.copy2(INSTALL / name, scripts / name)
    shutil.copy2(REPO / "ops/scripts/lib/claude_settings.py", scripts / "lib/claude_settings.py")
    (scripts / "fleet_lib").mkdir()
    for name in ("context_budget.py", "context_budget.json"):
        shutil.copy2(REPO / "ops/scripts/fleet_lib" / name, scripts / "fleet_lib" / name)
    home = _claude_host(tmp_path / "home")
    r = _run(scripts / "install-claude-usage-defaults.sh", home)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert json.loads(_settings(home).read_text())["model"] == "opusplan"


def test_one_source_of_truth_for_the_defaults():
    gov = GOV.read_text()
    assert "install-claude-usage-defaults.sh" in gov
    assert "Read(node_modules/**)" not in gov


# ── usage-defaults installer ─────────────────────────────────────────────────
def test_applies_on_a_claude_host_under_a_minimal_path(tmp_path):
    r = _run(SCRIPT, _claude_host(tmp_path))
    assert r.returncode == 0, r.stderr
    data = json.loads(_settings(tmp_path).read_text())
    assert data["model"] == "opusplan"
    assert data["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "200000"
    assert "Read(node_modules/**)" in data["permissions"]["deny"]
    assert stat.S_IMODE(_settings(tmp_path).stat().st_mode) == 0o600  # new file: private
    assert not (tmp_path / ".claude" / "settings.json.bak.usage-defaults").exists()


def test_second_run_changes_nothing_and_takes_no_backup(tmp_path):
    _claude_host(tmp_path)
    _run(SCRIPT, tmp_path)
    before = _settings(tmp_path).read_bytes()
    r = _run(SCRIPT, tmp_path)
    assert r.returncode == 0 and "already present" in r.stdout
    assert _settings(tmp_path).read_bytes() == before
    assert not (tmp_path / ".claude" / "settings.json.bak.usage-defaults").exists()


def test_existing_file_is_backed_up_and_keeps_its_mode(tmp_path):
    _claude_host(tmp_path)
    s = _settings(tmp_path)
    s.parent.mkdir()
    s.write_text(json.dumps({"model": "sonnet", "theme": "dark"}))
    s.chmod(0o640)
    r = _run(SCRIPT, tmp_path)
    assert r.returncode == 0, r.stderr
    data = json.loads(s.read_text())
    assert data["model"] == "sonnet" and data["theme"] == "dark"  # user choices kept
    assert stat.S_IMODE(s.stat().st_mode) == 0o640
    bak = s.with_name("settings.json.bak.usage-defaults")
    assert json.loads(bak.read_text()) == {"model": "sonnet", "theme": "dark"}
    assert not [p for p in s.parent.iterdir() if p.name.startswith(".settings.json.")]


@pytest.mark.parametrize("content", ["{not json", "[1, 2]", '{"env": "x"}',
                                     '{"permissions": {"deny": "x"}}'])
def test_unusable_settings_fail_loudly_and_are_left_untouched(tmp_path, content):
    _claude_host(tmp_path)
    s = _settings(tmp_path)
    s.parent.mkdir()
    s.write_text(content)
    r = _run(SCRIPT, tmp_path)
    assert r.returncode == 3, (r.stdout, r.stderr)
    assert "COULD NOT APPLY" in r.stderr
    assert s.read_text() == content


@needs_no_system_claude
def test_noop_without_claude(tmp_path):
    r = _run(SCRIPT, tmp_path)
    assert r.returncode == 0, r.stderr
    assert "not installed" in r.stdout
    assert not (tmp_path / ".claude").exists()


def test_unknown_option_is_a_usage_error(tmp_path):
    assert _run(SCRIPT, tmp_path, "--forse").returncode == 2


def test_no_python_is_could_not_apply(tmp_path):
    """A host with no usable python3 anywhere resolve_python looks: exit 3, a clear message."""
    _claude_host(tmp_path)
    tools = tmp_path / "tools"  # the few utilities the script itself needs, no python3
    tools.mkdir()
    for t in ("dirname", "uname", "sed"):
        src = shutil.which(t, path=MINIMAL_PATH)
        if src:
            (tools / t).symlink_to(src)
    have_system_python = any(Path(p).exists() for p in
                             ("/opt/homebrew/bin/python3", "/usr/local/bin/python3",
                              "/usr/bin/python3"))
    if have_system_python:
        pytest.skip("resolve_python's fixed fallbacks exist here; covered on hosts without them")
    env = dict(_env(tmp_path), PYTHON="/nonexistent/python3", PATH=str(tools))
    r = subprocess.run(["/bin/bash", str(SCRIPT)], env=env, capture_output=True, text=True)
    assert r.returncode == 3, (r.stdout, r.stderr)
    assert "no python3" in r.stderr


# ── governance installer ─────────────────────────────────────────────────────
@needs_no_system_claude
def test_governance_noop_when_claude_not_installed(tmp_path):
    r = _run(GOV, tmp_path)
    assert r.returncode == 0, r.stderr
    assert "not installed" in r.stdout
    assert "Warning" not in r.stdout  # nothing else runs, not even the deploy warnings
    assert not (tmp_path / ".claude.json").exists()
    assert not (tmp_path / ".claude").exists()


@needs_no_system_claude
def test_governance_check_is_not_gated(tmp_path):
    r = _run(GOV, tmp_path, "--check")
    assert "not installed" not in r.stdout


def test_governance_applies_defaults_on_a_claude_host(tmp_path):
    r = _run(GOV, _claude_host(tmp_path))
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert json.loads(_settings(tmp_path).read_text())["model"] == "opusplan"


def test_governance_refuses_unusable_settings(tmp_path):
    """A malformed settings.json is reported (exit 3) and left byte-identical — it used to be
    treated as {} by the MCP-approvals step and overwritten with a fleet-only file."""
    _claude_host(tmp_path)
    s = _settings(tmp_path)
    s.parent.mkdir()
    s.write_text("{not json")
    r = _run(GOV, tmp_path)
    assert r.returncode == 3, (r.stdout, r.stderr)
    assert "left untouched" in r.stderr
    assert s.read_text() == "{not json"
    assert not list(s.parent.glob("settings.json.bak.*"))


def test_governance_propagates_a_failed_defaults_step(tmp_path):
    """Approvals succeed but usage defaults cannot (env is not an object): non-zero, loudly."""
    _claude_host(tmp_path)
    s = _settings(tmp_path)
    s.parent.mkdir()
    s.write_text('{"env": ["not", "an", "object"]}')
    r = _run(GOV, tmp_path)
    assert r.returncode == 3, (r.stdout, r.stderr)
    assert "usage defaults NOT applied" in r.stderr
    assert json.loads(s.read_text())["env"] == ["not", "an", "object"]
