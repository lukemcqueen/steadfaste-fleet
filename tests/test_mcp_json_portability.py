"""`.mcp.json` must work on EVERY host, not only the one it was edited on.

2026-12-04: commit 61a01a4f replaced `~` with a hardcoded macOS home path
because Claude Code does not shell-expand `~`. That fixed the macOS host and
broke every other host — on Linux the five governance servers ENOENT, so
Claude Code has no begin_change/end_change and governance silently does not
exist there.

The fix: resolve `$HOME` AT SPAWN TIME. `/bin/bash -c` expands `$HOME` from the
child environment on both macOS and Linux, so ONE committed `.mcp.json` serves
every host. These tests pin that shape and forbid host-specific literals.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
MCP_JSON = REPO / ".mcp.json"

EXPECTED = {"loop-governance", "review", "tasks", "executor", "agent-bus"}


def _servers() -> dict:
    return json.loads(MCP_JSON.read_text())["mcpServers"]


def test_all_five_governance_servers_are_declared():
    assert set(_servers()) == EXPECTED


def test_no_host_specific_absolute_paths():
    """A hardcoded macOS or Linux home is the bug this file exists to stop."""
    for name, spec in _servers().items():
        blob = " ".join([str(spec.get("command", ""))] + [str(a) for a in spec.get("args") or []])
        assert "/Users/" not in blob, f"{name} hardcodes a macOS home: {blob}"
        assert not re.search(r"/home/[^/\s\"']+/", blob), f"{name} hardcodes a Linux home: {blob}"


def test_home_is_resolved_at_spawn_time():
    """`command` must be a real executable (bash), and `$HOME` must appear in the args."""
    for name, spec in _servers().items():
        assert spec.get("command") == "/bin/bash", f"{name}: command must be /bin/bash"
        args = [str(a) for a in spec.get("args") or []]
        assert "-c" in args, f"{name}: needs bash -c"
        joined = " ".join(args)
        assert "$HOME" in joined, f"{name}: $HOME is not resolved at spawn time"
        if name in {"loop-governance", "review"}:
            assert "--role" in joined, f"{name}: missing --role"


def test_agent_name_is_host_derived_never_a_host_literal():
    raw = MCP_JSON.read_text()
    assert "titusclaude" not in raw, "AGENT_NAME must not name one host's agent"
    for name, spec in _servers().items():
        joined = " ".join([str(spec.get("command", ""))] + [str(a) for a in spec.get("args") or []])
        assert "AGENT_NAME" in joined, f"{name}: AGENT_NAME is not set at all"
        assert "agent.env" in joined, (
            f"{name}: AGENT_NAME must be read from the host's canonical agent.env")
