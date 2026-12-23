#!/usr/bin/env python3
"""Claude Code PreToolUse hook: no native write in a repo without a live governance lock.

A translator only. It turns a Bash/Write/Edit/MultiEdit/NotebookEdit payload into the normalized
event of the shared gate, ~/.steadfaste-fleet/scripts/lib/write-gate.py (contract, decision order
and limits in its docstring), runs it, and emits its refusal in Claude Code's shape. Every other
tool passes without running it.

Fail closed, same shape as session-store-hook.py: Claude Code treats a hook exit other than 2 as
NON-blocking, so the installed command is `<python> <this file> || exit 2` and every failure here
(bad payload, gate missing, non-zero exit, timeout, unreadable answer) exits 2. The gate's own
worst case is 20 s; this file gives it 25 s and Claude Code gives this file 30 s, so a timeout is
always decided here and not by the harness.

Install (idempotent; other hooks kept):
    python3 write-gate-hook.py --install ~/.claude/settings.json "<python> <path> || exit 2"
`--core <path>` runs another copy of the gate (tests, probes). Wired by
ops/scripts/install/install-claude-governance.sh; deployed by fleet-update.sh to
~/.steadfaste-fleet/harnesses/claude-code/write-gate-hook.py.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Optional, TextIO

CORE = Path.home() / ".steadfaste-fleet" / "scripts" / "lib" / "write-gate.py"
PATH_FIELD = {"Write": "file_path", "Edit": "file_path", "MultiEdit": "file_path",
              "NotebookEdit": "notebook_path"}
MATCHER = "Bash|Write|Edit|MultiEdit|NotebookEdit"
HOOK_TIMEOUT = 30
CORE_TIMEOUT = 25


def to_event(payload: dict) -> Optional[dict]:
    """The normalized event, or None for a tool this gate does not cover."""
    tool = payload.get("tool_name")
    tool_input = payload.get("tool_input") or {}
    event = {"harness": "claude-code", "cwd": payload.get("cwd") or ""}
    if tool == "Bash":
        return {**event, "kind": "shell", "command": tool_input.get("command")}
    if tool in PATH_FIELD:
        path = tool_input.get(PATH_FIELD[tool])
        return {**event, "kind": "write", "paths": [path] if path else []}
    return None


def run_core(event: dict, core: Path = CORE, timeout: float = CORE_TIMEOUT) -> dict:
    """The gate's answer. Raises when there is none."""
    proc = subprocess.run([sys.executable, str(core)], input=json.dumps(event),
                          capture_output=True, encoding="utf-8", timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"gate exited {proc.returncode}: {proc.stderr.strip()}")
    answer = json.loads(proc.stdout)
    if answer["decision"] not in ("allow", "deny"):
        raise ValueError(f"unknown decision {answer['decision']!r}")
    return answer


def deny_payload(message: str) -> dict:
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": message,
    }}


def handle(payload: dict, out: TextIO, core: Path = CORE) -> int:
    event = to_event(payload)
    if event is None:
        return 0
    answer = run_core(event, core)
    if answer["decision"] == "deny":
        out.write(json.dumps(deny_payload(answer["message"])) + "\n")
    return 0


def merge_settings(settings: dict, command: str) -> dict:
    hooks = settings.setdefault("hooks", {})
    entries = []
    for entry in hooks.get("PreToolUse", []):
        before = entry.get("hooks", [])
        kept = [h for h in before if "write-gate-hook.py" not in str(h.get("command", ""))]
        if kept or not before:  # a user hook sharing our entry stays
            entries.append({**entry, "hooks": kept} if len(kept) != len(before) else entry)
    entries.append({"matcher": MATCHER, "hooks": [
        {"type": "command", "command": command, "timeout": HOOK_TIMEOUT}]})
    hooks["PreToolUse"] = entries
    return settings


def main(argv: list) -> int:
    if argv[:1] == ["--install"]:
        settings_path = Path(argv[1]).expanduser()
        data = json.loads(settings_path.read_text()) if settings_path.exists() else {}
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(json.dumps(merge_settings(data, argv[2]), indent=2) + "\n")
        print(f"write-gate hook registered in {settings_path}")
        return 0
    core = Path(argv[1]) if argv[:1] == ["--core"] else CORE
    return handle(json.loads(sys.stdin.buffer.read().decode("utf-8")), sys.stdout, core)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except SystemExit:
        raise
    except BaseException as exc:  # noqa: BLE001 — every failure blocks (exit 2), never allows
        sys.stderr.write(f"write-gate hook failed closed: {type(exc).__name__}: {exc}\n")
        sys.exit(2)
