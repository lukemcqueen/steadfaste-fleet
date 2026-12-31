#!/usr/bin/env python3
"""Codex PreToolUse hook: no shell write or apply_patch in a repo without a live governance lock.

A translator only. It turns a Codex payload into the normalized event of the shared gate,
~/.steadfaste-fleet/scripts/lib/write-gate.py, and emits its refusal in Codex's shape.
The gate and its default classifier run in this hook's interpreter. Codex's registered
timeout still bounds the entire call, including imports and classification.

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

import contextlib
import importlib.util
import io
import json
import os
import re
import sys
from pathlib import Path
from typing import Optional

CORE = Path.home() / ".steadfaste-fleet" / "scripts" / "lib" / "write-gate.py"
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


def ask_core(event: dict, core: Path = CORE) -> Optional[str]:
    """The gate's refusal text, or None when it allows. Raises when there is no verdict."""
    spec = importlib.util.spec_from_file_location("fleet_codex_write_gate", core)
    if spec is None or spec.loader is None:
        raise AdapterError(f"cannot load {core}")
    gate = importlib.util.module_from_spec(spec)
    # Codex can ignore malformed stdout with exit 0. Keep its decision channel silent
    # and treat an unexpected print from the gate or classifier as a failed check.
    with contextlib.redirect_stdout(io.StringIO()) as stdout:
        spec.loader.exec_module(gate)
        try:
            verdict = gate.decide(event, in_process_classification=True)
        except gate.ProcessPressure as exc:
            return str(exc)
    if stdout.tell():
        raise AdapterError("the gate unexpectedly wrote to stdout")
    decision = verdict.get("decision") if isinstance(verdict, dict) else None
    if decision == "allow":
        return None
    if decision == "deny":
        return str(verdict.get("message") or verdict.get("reason") or "write refused")
    raise AdapterError(f"the gate returned no decision: {repr(verdict)[:200]}")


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
    sys.dont_write_bytecode = True
    try:
        code = main()
    except BaseException as exc:  # noqa: BLE001 - every failure blocks (exit 2), never allows
        sys.stderr.write(
            f"GOVERNANCE UNAVAILABLE - codex write-gate hook failed closed: "
            f"{type(exc).__name__}: {ascii(str(exc))}\n"
            "Ask the operator to run: bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh\n")
        code = 2
    sys.exit(code)
