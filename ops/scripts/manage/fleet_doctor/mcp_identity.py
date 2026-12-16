"""Doctor check: running fleet MCP servers carry THIS host's agent identity.

2026-12-16: a Claude session's `tasks` server, started 2026-12-10 by an older launcher,
kept running with AGENT_NAME=claude. task-db.py connects as `mycortex_reader_<name>`, so
every task call died with `role "mycortex_reader_claude" does not exist` while the config
on disk (and every newer session) resolved the real name. Nothing flagged it: the config
was right, only the long-running process was stale.

This check reads the environment of each running fleet MCP server and compares its
AGENT_NAME with the host's agent.env. A mismatch is a WARN naming the pid (a server is
per-session, so the session reconnects it — or the stale process is stopped).
"""

import os
import re
import subprocess
from pathlib import Path

AGENT_ENV = Path(os.path.expanduser("~/.steadfaste-fleet/agent.env"))
# The fleet's MCP server entry points that read AGENT_NAME for their identity.
SERVER_SCRIPTS = ("task-mcp.py", "loop-gov-mcp.py", "fleet-bus-mcp.py",
                  "fleet-context-mcp.py", "executor-mcp.py")


def _expected_agent(path: Path = None) -> str:
    path = path or AGENT_ENV
    try:
        for line in path.read_text().splitlines():
            m = re.match(r"\s*(?:export\s+)?AGENT_NAME=(.*)", line)
            if m:
                return m.group(1).strip().strip("\"'").strip()
    except OSError:
        pass
    return ""


def _running_servers():
    """[(pid, script)] of this user's running fleet MCP servers."""
    out = subprocess.run(["ps", "-U", str(os.getuid()), "-o", "pid=,command="],
                         capture_output=True, text=True, timeout=20).stdout
    found = []
    for line in out.splitlines():
        pid, _, cmd = line.strip().partition(" ")
        for script in SERVER_SCRIPTS:
            if re.search(r"(^|[\s/])" + re.escape(script) + r"(\s|$)", cmd):
                found.append((int(pid), script))
                break
    return found


def _process_agent_name(pid: int):
    """AGENT_NAME in a process's environment; None when absent or unreadable (unknown)."""
    try:
        env = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
        for item in env:
            if item.startswith(b"AGENT_NAME="):
                return item[len(b"AGENT_NAME="):].decode(errors="replace")
        return None  # not set in its environment: the server resolves it itself — unknown
    except OSError:
        pass
    # macOS: BSD `ps eww` (no dash) appends the environment to the command — verified against
    # a real child process by test_real_process_environment_is_read (not injected).
    try:
        out = subprocess.run(["ps", "eww", "-p", str(pid), "-o", "command="],
                             capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    if not out.strip():
        return None
    m = re.search(r"(?:^|\s)AGENT_NAME=(\S*)", out)
    return m.group(1) if m else None  # `ps eww` shows no AGENT_NAME: unknown, not a mismatch


def check_mcp_server_identity(res, servers=None, process_agent=None, expected=None) -> None:
    expected = _expected_agent() if expected is None else expected
    if not expected:
        res.add("MCP server identity", "SKIP", "no AGENT_NAME in agent.env — nothing to compare")
        return
    servers = _running_servers() if servers is None else servers
    process_agent = process_agent or _process_agent_name
    stale, checked = [], 0
    for pid, script in servers:
        got = process_agent(pid)
        if got is None:
            continue
        checked += 1
        if got != expected:
            stale.append((pid, script, got))
    if stale:
        who = "; ".join(f"pid {p} {s} runs as '{g}'" for p, s, g in stale)
        res.add("MCP server identity", "WARN",
                f"{len(stale)} running server(s) disagree with agent.env ('{expected}'): {who}",
                "reconnect the server from its session (/mcp), or stop the stale process: "
                + " ".join(f"kill {p}" for p, _s, _g in stale))
    else:
        res.add("MCP server identity", "PASS",
                f"{checked} running fleet MCP server(s) all run as '{expected}'")
