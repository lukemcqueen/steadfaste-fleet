#!/usr/bin/env python3
"""MCP server commands/args must resolve on THIS host — foreign-home paths FAIL.

2026-12-04 (moses): the fleet repo's tracked .mcp.json hardcoded another host's
absolute paths, so every governance server ENOENT'd at spawn on Linux and the
Claude bot silently lost begin_change/end_change. Claude Code interpolates
nothing in command/args, so an absolute path whose home component (/home,
/Users, ...) does not exist locally is a hard failure.

Hermetic: fixtures are tmp files; the real ~/.claude.json, ~/steadfaste-fleet
and ~/.pi/agent/mcp.json are never read (module constants are monkeypatched).
The foreign-path fixture uses /nonexistent-home (missing on EVERY host) rather
than a /Users/... literal, so the test is deterministic on macOS and Linux —
the real-world class is simply "another host's home tree".
"""
import sys
import importlib.util
import json
from pathlib import Path

BASE = Path(__file__).resolve().parents[1] / "ops/scripts/manage/fleet_doctor"
spec = importlib.util.spec_from_file_location("fleet_doctor_mcp_paths_test", BASE / "mcp_names.py")
mod = importlib.util.module_from_spec(spec)
sys.modules["fleet_doctor_mcp_paths_test"] = mod
spec.loader.exec_module(mod)

FOREIGN = "/nonexistent-home"


class FakeRes:
    def __init__(self):
        self.checks = []

    def add(self, name, status, detail="", fix=""):
        self.checks.append((name, status, detail, fix))


def run(tmp_path, claude_servers=None, repo_servers=None, pi_servers=None):
    """Point all three sources at tmp files; claude_servers etc are mcpServers dicts."""
    cj = tmp_path / "claude.json"
    if claude_servers is not None:
        cj.write_text(json.dumps({"mcpServers": claude_servers}), encoding="utf-8")
    repo = tmp_path / "repo.mcp.json"
    if repo_servers is not None:
        repo.write_text(json.dumps({"mcpServers": repo_servers}), encoding="utf-8")
    pi = tmp_path / "pi-mcp.json"
    if pi_servers is not None:
        pi.write_text(json.dumps({"mcpServers": pi_servers}), encoding="utf-8")

    old_cj, old_repo, old_pi = mod.CLAUDE_MCP, mod.REPO_MCP, mod.PI_MCP
    try:
        mod.CLAUDE_MCP = [cj]
        mod.REPO_MCP = repo
        mod.PI_MCP = pi
        res = FakeRes()
        mod.check_mcp_command_paths(res)
        return res.checks
    finally:
        mod.CLAUDE_MCP, mod.REPO_MCP, mod.PI_MCP = old_cj, old_repo, old_pi


def _status(checks):
    return checks[0][1] if checks else None


def test_passes_with_no_configs(tmp_path):
    checks = run(tmp_path)
    assert _status(checks) == "PASS", checks


def test_passes_when_all_paths_local(tmp_path):
    checks = run(
        tmp_path,
        claude_servers={"loop-governance": {
            "command": "/usr/bin/python3", "args": ["/opt/fleet/tools/loop-gov-mcp.py"]}},
        repo_servers={"tasks": {
            "command": "/usr/bin/python3", "args": ["/opt/fleet/scripts/task-mcp.py"]}},
        pi_servers={"fleet-context": {"args": ["/opt/fleet/scripts/fleet-context-mcp.py"]}},
    )
    assert _status(checks) == "PASS", checks


def test_fails_on_foreign_home_in_user_scope(tmp_path):
    checks = run(
        tmp_path,
        claude_servers={"review": {
            "command": FOREIGN + "/.steadfaste-fleet/venv/bin/python3",
            "args": [FOREIGN + "/.steadfaste-fleet/tools/loop-governance/loop-gov-mcp.py"]}},
    )
    assert _status(checks) == "FAIL", checks
    assert "~/.claude.json:review" in checks[0][2], checks[0][2]
    assert "not on this host" in checks[0][2], checks[0][2]


def test_fails_on_foreign_home_in_repo_file(tmp_path):
    checks = run(
        tmp_path,
        repo_servers={"agent-bus": {
            "command": FOREIGN + "/.steadfaste-fleet/venv/bin/python3",
            "args": [FOREIGN + "/.steadfaste-fleet/scripts/fleet-bus-mcp.py"]}},
    )
    assert _status(checks) == "FAIL", checks
    assert "~/steadfaste-fleet/.mcp.json:agent-bus" in checks[0][2], checks[0][2]


def test_fails_on_foreign_home_in_pi_config(tmp_path):
    checks = run(
        tmp_path,
        pi_servers={"fleet-context": {
            "args": [FOREIGN + "/.steadfaste-fleet/scripts/fleet-context-mcp.py"]}},
    )
    assert _status(checks) == "FAIL", checks
    assert "~/.pi/agent/mcp.json:fleet-context" in checks[0][2], checks[0][2]


def test_bare_command_names_are_fine(tmp_path):
    # Non-absolute commands (python3, uvx) and non-path args (--role, names)
    # must not be treated as foreign paths.
    checks = run(
        tmp_path,
        claude_servers={"review": {
            "command": "python3",
            "args": [FOREIGN + "/tools/loop-gov-mcp.py", "--role", "review"]}},
    )
    # An absolute arg with a missing home is STILL foreign even when the
    # command itself is a bare name — args are checked too.
    assert _status(checks) == "FAIL", checks


def test_bare_command_and_local_args_are_fine(tmp_path):
    checks = run(
        tmp_path,
        claude_servers={"review": {
            "command": "python3",
            "args": ["/opt/fleet/tools/loop-gov-mcp.py", "--role", "review"]}},
    )
    assert _status(checks) == "PASS", checks


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-v"]))
