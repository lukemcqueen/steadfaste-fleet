"""The Claude usage defaults are MANDATORY fleet-wide (operator 2026-12-09, task_event #472), and
Claude governance runs IF Claude Code is installed (operator, same day): fleet-update deploys
both installers and RUNS install-claude-governance.sh on every update; it no-ops without Claude
and otherwise applies the usage defaults through install-claude-usage-defaults.sh."""
import json
import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "ops" / "scripts" / "install" / "install-claude-usage-defaults.sh"
UPDATE = REPO / "ops" / "scripts" / "fleet-update.sh"


def _run(home, *args, path=None):
    env = {"HOME": str(home), "PATH": path or "/usr/bin:/bin", "PY_CMD": "python3"}
    return subprocess.run(["/bin/bash", str(SCRIPT), *args], env=env, capture_output=True, text=True)


def test_fleet_update_deploys_and_runs_it_every_update():
    text = UPDATE.read_text()
    assert ('register "ops/scripts/install/install-claude-usage-defaults.sh" '
            '"${FLEET_DEPLOY_HOME}/scripts/install-claude-usage-defaults.sh"') in text
    assert ('register "ops/scripts/install/install-claude-governance.sh" '
            '"${FLEET_DEPLOY_HOME}/scripts/install-claude-governance.sh"') in text
    loop = text[text.index("for _harness_installer in"):]
    loop = loop[:loop.index("; do")]
    assert "install-claude-governance.sh" in loop.split()
    assert "install-claude-usage-defaults.sh" not in loop.split()  # run once, via governance


def test_applies_on_a_claude_host(tmp_path):
    (tmp_path / ".claude").mkdir()
    r = _run(tmp_path)
    assert r.returncode == 0, r.stderr
    data = json.loads((tmp_path / ".claude" / "settings.json").read_text())
    assert data["model"] == "opusplan"
    assert data["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "200000"
    assert "Read(node_modules/**)" in data["permissions"]["deny"]
    r2 = _run(tmp_path)
    assert "already present" in r2.stdout


def test_noop_without_claude(tmp_path):
    r = _run(tmp_path)  # PATH=/usr/bin:/bin has no claude; no ~/.claude
    assert r.returncode == 0
    assert "not present" in r.stdout
    assert not (tmp_path / ".claude").exists()


def test_governance_installer_delegates():
    gov = (REPO / "ops/scripts/install/install-claude-governance.sh").read_text()
    assert "install-claude-usage-defaults.sh" in gov
    assert "Read(node_modules/**)" not in gov  # one source of truth


GOV = REPO / "ops" / "scripts" / "install" / "install-claude-governance.sh"


def _gov(home, *args):
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
    return subprocess.run(["/bin/bash", str(GOV), *args], env=env, capture_output=True, text=True)


def test_governance_noop_when_claude_not_installed(tmp_path):
    r = _gov(tmp_path)
    assert r.returncode == 0, r.stderr
    assert "not installed" in r.stdout
    assert not (tmp_path / ".claude.json").exists()
    assert not (tmp_path / ".claude").exists()


def test_governance_check_and_remove_are_not_gated(tmp_path):
    r = _gov(tmp_path, "--check")
    assert "not installed" not in r.stdout
