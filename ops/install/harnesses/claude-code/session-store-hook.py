#!/usr/bin/env python3
"""Claude Code PreToolUse hook: keep an agent inside its own project's session store.

Asks the shared policy ~/.steadfaste-fleet/scripts/lib/session-store-guard.py (contract and
residuals in its docstring) whether a Read/Grep/Glob/Bash call reads, or a Write/Edit call
writes into, ANOTHER project's memory or transcripts, and denies it with the exact grant command
the operator can run. Same fail-closed shape as no-verify-hook.py: Claude Code treats a hook exit
other than 2 as NON-blocking, so the installed command is `<python> <this file> || exit 2` and
the entrypoint maps every failure to exit 2. If the policy cannot load or raises, a coarse
store-fingerprint pattern decides — only calls that name a store are refused, so a broken policy
never freezes ordinary work. Recovery: run bash ~/steadfaste-fleet/ops/scripts/fleet-update.sh
from the operator's own terminal.

Install (idempotent; other hooks kept):
    python3 session-store-hook.py --install ~/.claude/settings.json "<python> <path> || exit 2"
Wired by ops/scripts/install/install-claude-governance.sh; deployed by fleet-update.sh to
~/.steadfaste-fleet/harnesses/claude-code/session-store-hook.py.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Optional, TextIO

GUARD = Path.home() / ".steadfaste-fleet" / "scripts" / "lib" / "session-store-guard.py"
MATCHER = "Read|Grep|Glob|Bash|Write|Edit|MultiEdit|NotebookEdit"
# Same coarse fallback as plugins/governance-enforcer/__init__.py (_SESSION_STORE_FALLBACK);
# tests/test_session_store_guard.py asserts the two stay identical.
FALLBACK = re.compile(
    r"\.claude/projects|\.codex/sessions|\.hermes/(?:sessions|memories)|\.pi/agent/sessions"
    r"|\.local/share/opencode|session-grants\.json|fleet-session-access",
    re.IGNORECASE,
)


def load_guard(path: Path = GUARD) -> Any:
    import importlib.util
    spec = importlib.util.spec_from_file_location("session_store_guard", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"no loader for {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def judge(payload: dict, guard: Any = None, guard_path: Path = GUARD) -> Optional[str]:
    """Reason to refuse, or None. Never raises for a policy problem: falls back closed."""
    tool = str(payload.get("tool_name") or "")
    tool_input = payload.get("tool_input") or {}
    try:
        mod = guard if guard is not None else load_guard(guard_path)
        return mod.find_cross_access(tool, tool_input, str(payload.get("cwd") or ""), "claude",
                                     str(payload.get("transcript_path") or ""))
    except Exception as exc:  # noqa: BLE001 — a broken guard must not open the gate
        if FALLBACK.search(json.dumps(tool_input, default=str)):
            return (f"call names a session store and the precise check failed "
                    f"({type(exc).__name__}: {exc}) — ask the operator to run fleet-update.sh")
        return None


def deny_payload(reason: str) -> dict:
    return {"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": (
            "SESSION STORE ACCESS REFUSED — " + reason + ". Agents stay in their own project's "
            "memory and transcripts; another project's store needs an operator grant (time-boxed, "
            "logged). Ask the operator and name the project; do not try another route."),
    }}


def handle(payload: dict, out: TextIO, guard: Any = None, guard_path: Path = GUARD) -> int:
    reason = judge(payload, guard, guard_path)
    if reason:
        out.write(json.dumps(deny_payload(reason)) + "\n")
    return 0


def merge_settings(settings: dict, command: str) -> dict:
    hooks = settings.setdefault("hooks", {})
    entries = [
        e for e in hooks.get("PreToolUse", [])
        if not any("session-store-hook.py" in str(h.get("command", "")) for h in e.get("hooks", []))
    ]
    entries.append({"matcher": MATCHER,
                    "hooks": [{"type": "command", "command": command, "timeout": 10}]})
    hooks["PreToolUse"] = entries
    return settings


def main(argv: list) -> int:
    if argv[:1] == ["--install"]:
        settings_path = Path(argv[1]).expanduser()
        data = json.loads(settings_path.read_text()) if settings_path.exists() else {}
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(json.dumps(merge_settings(data, argv[2]), indent=2) + "\n")
        print(f"session-store hook registered in {settings_path}")
        return 0
    return handle(json.loads(sys.stdin.read() or "{}"), sys.stdout)


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except SystemExit:
        raise
    except BaseException as exc:  # noqa: BLE001 — every failure blocks (exit 2), never allows
        sys.stderr.write(f"session-store hook failed closed: {type(exc).__name__}: {exc}\n")
        sys.exit(2)
