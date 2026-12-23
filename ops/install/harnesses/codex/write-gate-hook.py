#!/usr/bin/env python3
"""Codex PreToolUse hook: no shell write or apply_patch in a repo without a live governance lock.

A translator only. It turns a Codex payload into the normalized event of the shared gate,
~/.steadfaste-fleet/scripts/lib/write-gate.py (contract, decision order and limits in its
docstring), runs it, and emits its refusal in Codex's shape. Every decision and remedy is the gate's.

Verified by execution on codex-cli 0.179.0 (docs/evidence/write-gate-codex-probe-2026-12-23.txt):
  - shell calls arrive as tool_name "Bash", file edits as "apply_patch"; both carry
    tool_input.command, and `cwd` is the call's own workdir, not the session's.
  - exit 2 + stderr blocks. It is used instead of the JSON decision on purpose: Codex RUNS the tool
    when a hook exits 0 with stdout it cannot parse, even with onFailure=block.
  - any other non-zero exit, or a timeout, blocks only because the installer registers the hook
    with onFailure="block".

Not covered: input sent to an already running shell session (write_stdin fires no hook), and MCP
tools (never sent here, so opening a lock over MCP is never blocked by this gate).
Registered by ops/scripts/install/install-codex-governance.sh.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
from pathlib import Path
from typing import Optional

CORE = Path.home() / ".steadfaste-fleet" / "scripts" / "lib" / "write-gate.py"
# Above the gate's 20 s worst case, below the 40 s hook timeout the installer registers.
CORE_TIMEOUT = 25
# Leading space is accepted: a content line that looks like a header only adds a path to check,
# while a missed header would be a missed file.
PATCH_PATH = re.compile(r"^\s*\*\*\*\s*(?:Add File|Update File|Delete File|Move to)\s*:(.*)$")
PATCH_OTHER = re.compile(r"^\*\*\*\s*(?:Begin Patch|End Patch|End of File|Environment ID\s*:.*)\s*$")


class AdapterError(Exception):
    """The payload or the gate's answer is not what was verified: block."""


def patch_paths(patch: str) -> list:
    paths = []
    for line in patch.splitlines():
        match = PATCH_PATH.match(line)
        if match:
            paths.append(match.group(1).strip())
        elif line.startswith("***") and not PATCH_OTHER.match(line):
            raise AdapterError(f"unknown apply_patch directive: {line[:80]!r}")
    if not paths or not all(paths):
        raise AdapterError("the apply_patch call names no file")
    return paths


def to_event(payload: dict) -> Optional[dict]:
    """The normalized event, or None for a tool this gate does not cover."""
    tool = payload.get("tool_name")
    if not isinstance(tool, str) or not tool:
        raise AdapterError("the payload has no tool_name")
    if tool not in ("Bash", "apply_patch"):
        return None
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    cwd = payload.get("cwd")
    if not isinstance(command, str) or not isinstance(cwd, str) or not os.path.isabs(cwd):
        raise AdapterError(f"the {tool} payload lacks tool_input.command or an absolute cwd")
    if tool == "Bash":
        return {"harness": "codex", "kind": "shell", "command": command, "cwd": cwd}
    return {"harness": "codex", "kind": "write", "paths": patch_paths(command), "cwd": cwd}


def ask_core(event: dict, core: Path = CORE, timeout: float = CORE_TIMEOUT) -> Optional[str]:
    """The gate's refusal text, or None when it allows. Raises when there is no verdict."""
    proc = subprocess.Popen([sys.executable, str(core)], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
                            start_new_session=True)
    try:
        out, err = proc.communicate(json.dumps(event), timeout=timeout)
    except subprocess.TimeoutExpired:
        # The whole group: a grandchild holding the pipe would otherwise outlive the bound.
        os.killpg(proc.pid, signal.SIGKILL)
        raise AdapterError(f"the gate gave no verdict in {timeout:g} s") from None
    if proc.returncode != 0:
        raise AdapterError(f"the gate exited {proc.returncode}: {err.strip()[-600:]}")
    verdict = json.loads(out)
    decision = verdict.get("decision") if isinstance(verdict, dict) else None
    if decision == "allow":
        return None
    if decision == "deny":
        return str(verdict.get("message") or verdict.get("reason") or "write refused")
    raise AdapterError(f"the gate returned no decision: {out.strip()[:200]!r}")


def main() -> int:
    payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    if not isinstance(payload, dict):
        raise AdapterError("the payload is not a JSON object")
    event = to_event(payload)
    refusal = ask_core(event) if event else None
    if refusal is None:
        return 0
    sys.stderr.buffer.write((refusal.rstrip() + "\n").encode("utf-8"))
    return 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except BaseException as exc:  # noqa: BLE001 - every failure blocks (exit 2), never allows
        sys.stderr.write(
            f"GOVERNANCE UNAVAILABLE - codex write-gate hook failed closed: "
            f"{type(exc).__name__}: {ascii(str(exc))}\n"
            "Ask the operator to run: bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh\n")
        sys.exit(2)
