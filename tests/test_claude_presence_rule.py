"""ONE rule for "is Claude Code installed here?" (cycle 12108).

The installers use claude_code_present() in ops/scripts/install/mcp-surface.inc.sh; the doctor
uses fleet_doctor.checks.claude_code_present(). Two languages, one rule: this test runs both
against the same host layouts under the minimal PATH fleet-update gets from
launchd/systemd/cron, and they must agree with each other and with the expected answer.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
HELPER = REPO / "ops" / "scripts" / "install" / "mcp-surface.inc.sh"
MINIMAL_PATH = "/usr/bin:/bin"
sys.path.insert(0, str(REPO / "ops" / "scripts" / "manage"))
from fleet_doctor import checks  # noqa: E402

pytestmark = pytest.mark.skipif(
    shutil.which("claude", path=MINIMAL_PATH) is not None,
    reason="claude in /usr/bin or /bin on this machine: absent layouts cannot be modelled")


def _exe(p):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("#!/bin/sh\nexit 0\n")
    p.chmod(0o755)


LAYOUTS = {
    # name: (builder(home, sysdir), expected)
    "nothing": (lambda h, s: None, False),
    "native installer ~/.local/bin": (lambda h, s: _exe(h / ".local/bin/claude"), True),
    "~/bin": (lambda h, s: _exe(h / "bin/claude"), True),
    "legacy ~/.claude/local": (lambda h, s: _exe(h / ".claude/local/claude"), True),
    "system dir (npm -g / Homebrew)": (lambda h, s: _exe(s / "claude"), True),
    "~/.claude.json only (has run)": (lambda h, s: (h / ".claude.json").write_text("{}"), True),
    "non-executable file": (lambda h, s: (h / ".local/bin").mkdir(parents=True)
                            or (h / ".local/bin/claude").write_text("x"), False),
    "~/.claude dir only": (lambda h, s: (h / ".claude").mkdir(), False),
    "settings.json only": (lambda h, s: (h / ".claude").mkdir()
                           or (h / ".claude/settings.json").write_text("{}"), False),
}


def _bash(home, sysdir):
    env = {"HOME": str(home), "PATH": MINIMAL_PATH, "MCP_CLI_FALLBACK_DIRS": str(sysdir)}
    r = subprocess.run(["/bin/bash", "-c", f'. "{HELPER}"; claude_code_present'],
                       env=env, capture_output=True, text=True)
    assert r.returncode in (0, 1), r.stderr
    return r.returncode == 0


def _python(home, sysdir, monkeypatch):
    monkeypatch.setattr(checks, "HOME", home)
    monkeypatch.setenv("PATH", MINIMAL_PATH)
    monkeypatch.setenv("MCP_CLI_FALLBACK_DIRS", str(sysdir))
    return checks.claude_code_present()


@pytest.mark.parametrize("name", list(LAYOUTS))
def test_installers_and_doctor_agree(name, tmp_path, monkeypatch):
    home, sysdir = tmp_path / "home", tmp_path / "sys"
    home.mkdir()
    sysdir.mkdir()
    build, expected = LAYOUTS[name]
    build(home, sysdir)
    assert _bash(home, sysdir) is expected, f"installer rule wrong for: {name}"
    assert _python(home, sysdir, monkeypatch) is expected, f"doctor rule wrong for: {name}"


def test_every_claude_installer_uses_the_shared_rule():
    inst = REPO / "ops" / "scripts" / "install"
    for name in ("install-claude-mcp.sh", "install-claude-governance.sh",
                 "install-claude-usage-defaults.sh"):
        text = (inst / name).read_text()
        assert "mcp-surface.inc.sh" in text and "claude_code_present" in text, name
        assert "command -v claude" not in text, f"{name} has its own PATH-only rule"
