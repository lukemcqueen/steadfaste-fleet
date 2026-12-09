"""fleet-doctor reports a missing Claude Code no-verify hook (residual r5 of
ops/scripts/lib/git-hook-bypass.py; cycle 11598)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
if str(_REPO / "ops" / "scripts" / "manage") not in sys.path:
    sys.path.insert(0, str(_REPO / "ops" / "scripts" / "manage"))

from fleet_doctor import checks  # noqa: E402
from fleet_doctor.results import Results  # noqa: E402


def _home(tmp_path, settings=None, deployed=True):
    if deployed:
        for rel in (".steadfaste-fleet/harnesses/claude-code/no-verify-hook.py",
                    ".steadfaste-fleet/scripts/lib/git-hook-bypass.py"):
            p = tmp_path / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("#")
    if settings is not None:
        (tmp_path / ".claude").mkdir()
        (tmp_path / ".claude" / "settings.json").write_text(json.dumps(settings))
        # A host where Claude Code has run has ~/.claude.json — part of the shared
        # presence rule (checks.claude_code_present, cycle 12108).
        (tmp_path / ".claude.json").write_text("{}")
    return tmp_path


def _run(monkeypatch, home, claude_cmd=None):
    monkeypatch.setattr(checks, "HOME", home)
    monkeypatch.setattr(checks.shutil, "which", lambda name: claude_cmd)
    # No system fallback dirs: a developer machine with Claude in /opt/homebrew must not
    # make "Claude absent" cases present.
    monkeypatch.setenv("MCP_CLI_FALLBACK_DIRS", "")
    res = Results()
    checks.check_claude_no_verify_hook(res)
    return [c for c in res.checks if c["name"] == "Claude no-verify hook"]


REG = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
    {"type": "command", "command": "python3 /x/no-verify-hook.py || exit 2"}]}]}}
NO_SHIM = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
    {"type": "command", "command": "python3 /x/no-verify-hook.py"}]}]}}


def test_silent_without_claude(monkeypatch, tmp_path):
    assert _run(monkeypatch, _home(tmp_path)) == []


def test_pass_when_registered(monkeypatch, tmp_path):
    out = _run(monkeypatch, _home(tmp_path, REG))
    assert [c["status"] for c in out] == ["PASS"]


@pytest.mark.parametrize("settings", [{}, {"hooks": {"PreToolUse": []}},
                                      {**REG, "disableAllHooks": True}, NO_SHIM])
def test_fail_when_missing_or_disabled(monkeypatch, tmp_path, settings):
    out = _run(monkeypatch, _home(tmp_path, settings))
    assert [c["status"] for c in out] == ["FAIL"]


def test_fail_when_not_deployed(monkeypatch, tmp_path):
    out = _run(monkeypatch, _home(tmp_path, REG, deployed=False))
    assert out and out[0]["status"] == "FAIL" and "not deployed" in out[0]["detail"]


def test_fail_when_cli_present_but_no_settings(monkeypatch, tmp_path):
    out = _run(monkeypatch, _home(tmp_path), claude_cmd="/opt/homebrew/bin/claude")
    assert [c["status"] for c in out] == ["FAIL"]
