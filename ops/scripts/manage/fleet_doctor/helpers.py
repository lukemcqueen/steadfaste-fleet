"""
Helpers — utility functions for running commands, HTTP checks, process detection, and name suggestions.
"""

import json
import os
import re
import subprocess
from pathlib import Path

from .config import CURL


def run(cmd, timeout=10):
    """Run a shell command, return (output, exit_code)."""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.stdout.strip(), r.returncode
    except (FileNotFoundError, PermissionError):
        # PermissionError: exec reports EACCES, not ENOENT, for a missing command when a PATH
        # directory cannot be searched (e.g. a home hidden by systemd ProtectHome).
        return "", -1
    except subprocess.TimeoutExpired:
        return "(timed out)", -1


def run_bg(cmd, timeout=10):
    """Run command, return output, ignore errors."""
    out, _ = run(cmd, timeout=timeout)
    return out


def http_get(url, timeout=10):
    """Curl-based HTTP check (with -k for localhost SSL)."""
    out, _ = run(
        [CURL, "-sk", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", str(timeout), url]
    )
    return out.strip()


def read_file(path):
    """Read a file, returning empty string on error."""
    try:
        return Path(path).read_text()
    except (FileNotFoundError, OSError):
        return ""


def is_bus_server_command(command):
    """True when a command line IS the bus server (ops/install/deploy/fleet-bus.service).

    Not one that only mentions it: a test run of tests/test_fleet_bus_bridge.py, an
    editor, or a shell quoting the start command is not a server on this host.
    """
    words = command.split()
    if not words or not re.match(r"(python[\d.]*|uvicorn)$", os.path.basename(words[0]), re.I):
        return False
    return any(os.path.basename(a) == "uvicorn" and b == "fleet_bus.server:app"
               for a, b in zip(words, words[1:]))


def bus_server_running():
    """Is the fleet-bus server process running on this host?"""
    out = run_bg(["ps", "-axww", "-o", "command="], timeout=5) or ""
    return any(is_bus_server_command(line) for line in out.splitlines())


def find_similar_name(name, valid_names):
    """Suggest a similar cron name from valid_names if one exists."""
    if not name or not valid_names:
        return None
    base = name.replace("-cron", "").replace("-daemon", "").replace("-job", "")
    for v in valid_names:
        if v == name:
            return None
        if v == base:
            return v
    norm = name.replace("_", "-").replace(" ", "-").lower()
    for v in valid_names:
        v_norm = v.replace("_", "-").replace(" ", "-").lower()
        if v_norm == norm:
            return v
    for v in valid_names:
        if abs(len(v) - len(name)) <= 2:
            diffs = sum(1 for a, b in zip(v, name) if a != b) + abs(len(v) - len(name))
            if diffs <= 2:
                return v
    for v in valid_names:
        if name.startswith(v) or v.startswith(name):
            return v
        if name.endswith(v) or v.endswith(name):
            return v
    return None
