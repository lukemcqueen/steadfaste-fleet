#!/usr/bin/env python3
"""Claude Code PostToolUse hook: record a SKILL.md read for the reflexion gate.

The Claude Code half of what Pi's extension does (pi/extensions/fleet-context.ts,
`pi.on("tool_result")`): when the HARNESS observes a real `Read` of
`<dir>/<skill>/SKILL.md`, it writes one event to the cortex store under the
governance session id. The pre-commit ritual gate (reflexion-check.py ->
store.sessions.loaded_skill) matches exactly that shape:
`tool_name='read'` and `content LIKE '%/<skill>/SKILL.md%'`.

Without this, a Claude Code session that read every always-skill was still
refused "'task-orient' not loaded this session": nothing recorded the read.

Design rules (same as Pi's):
  * The session key comes from the server's own answer (`loop-gov.py
    session_identity`), never a second derivation. Another session's lock on the
    directory this one runs in is never the key (see `evidence_key`).
  * Only skill reads are recorded; the store is evidence, not a transcript.
  * A failure is REPORTED on stderr, never silent, and never blocks the tool
    call (exit 0 always): a PostToolUse hook observes, it does not gate.

Install: `bash ops/scripts/install/install-claude-governance.sh` merges the
hook into ~/.claude/settings.json (idempotent; existing hooks kept).
Test:    tests/test_claude_skill_load_hook.py
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable, Optional, TextIO

HOOK_NAME = "skill-load-hook.py"
FLEET = Path(os.environ.get("FLEET_DEPLOY_HOME", Path.home() / ".steadfaste-fleet"))
GOV_CLI = Path(os.environ.get("FLEET_GOVERNANCE_CLI", FLEET / "scripts" / "loop-gov.py"))
CONTEXT_TOOLS = FLEET / "services" / "mycortex-mem" / "context_tools.py"


def skill_read_path(payload: dict) -> Optional[str]:
    """The path when this is a Read of `<dir>/<skill>/SKILL.md`, else None."""
    if payload.get("tool_name") != "Read":
        return None
    path = (payload.get("tool_input") or {}).get("file_path") or ""
    if not path.endswith("/SKILL.md"):
        return None
    skill = path[: -len("/SKILL.md")].rsplit("/", 1)[-1]
    return path if skill else None


# An id the server mints for a caller that named no session; the gate accepts a
# lock carrying one (reflexion-check.SHARED_SESSION_ID, pinned equal in the test).
SHARED_SESSION_ID = re.compile(r"sess_[0-9a-f]{12}")


def evidence_key(identity: dict) -> str:
    """The id the gate will look under, from one `session_identity` answer.

    `effective_session_id` is the id of whatever lock covers the directory, which
    may be ANOTHER session's. The gate never reads another named session's
    evidence. 2026-12-30: a session started in a checkout locked by a peer worked in its own
    worktree; its skill reads were filed under the peer's id, so its commits were
    refused and the peer was credited with reads it never made.
    """
    effective = str(identity.get("effective_session_id") or "").strip()
    own = str(identity.get("session_id") or "").strip()
    if identity.get("lock_is_mine") or SHARED_SESSION_ID.fullmatch(effective):
        return effective
    return own or effective


def resolve_session_key(session_id: str, cwd: str) -> str:
    """The evidence id for this Claude session ("" if unknown)."""
    env = dict(os.environ, CLAUDE_CODE_SESSION_ID=session_id)
    py = FLEET / "venv" / "bin" / "python"
    try:
        out = subprocess.run(
            [str(py if py.exists() else sys.executable), str(GOV_CLI),
             "session_identity", "{}"],
            capture_output=True, text=True, timeout=20, env=env,
            cwd=cwd if cwd and Path(cwd).is_dir() else None,
        ).stdout
        return evidence_key(json.loads(out[out.index("{"):]))
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""


CLAUDE_LABEL = "sess_claude_session_"


def own_key(session_id: str) -> str:
    """This Claude context's own governance id (same form as reflexion-check's)."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (session_id or "").strip())
    cleaned = re.sub(r"\.{2,}", ".", cleaned).strip("._-")[:80]
    return CLAUDE_LABEL + cleaned if cleaned else ""


def gate_key(effective: str, session_id: str) -> str:
    """The key the reflexion gate READS (reflexion-check.evidence_session_id).

    After `/clear` the covering lock keeps the old context's id, so
    `session_identity` answers with it; but the gate asks for the skills under
    the CURRENT context's id, since they must be loaded again. Writing under the
    lock's id left every skill read invisible and every commit refused.
    """
    own = own_key(session_id)
    if own and effective.startswith(CLAUDE_LABEL) and effective != own:
        return own
    return effective


def record_event(*, tool_name: str, content: dict, session_key: str) -> None:
    """Write through the one shared implementation (context_tools.session_tool_event)."""
    import importlib.util

    sys.path.insert(0, str(CONTEXT_TOOLS.parent))
    spec = importlib.util.spec_from_file_location("fleet_context_tools", CONTEXT_TOOLS)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    out = mod.session_tool_event({"tool_name": tool_name, "content": content,
                                  "session_key": session_key})
    if '"recorded": true' not in out:
        raise RuntimeError(out)


def handle(payload: dict,
           resolve: Callable[[str, str], str] = resolve_session_key,
           record: Callable[..., None] = record_event,
           err: TextIO = sys.stderr) -> int:
    path = skill_read_path(payload)
    if path is None:
        return 0
    key = resolve(str(payload.get("session_id") or ""), str(payload.get("cwd") or ""))
    if not key:
        err.write(f"FLEET_TOOL_EVENT read NOT RECORDED ({path}): could not resolve the "
                  "governance session id; the reflexion gate will report this skill "
                  "NOT-LOADED.\n")
        return 0
    key = gate_key(key, str(payload.get("session_id") or ""))
    try:
        record(tool_name="read", content={"path": path}, session_key=key)
    except Exception as exc:  # noqa: BLE001 — reported, never raised into the harness
        err.write(f"FLEET_TOOL_EVENT read FAILED ({path}): {exc}\n")
    return 0


def merge_settings(settings: dict, command: str) -> dict:
    """Add (or re-point) this hook under PostToolUse/Read; keep everything else."""
    hooks = settings.setdefault("hooks", {})
    entries = [
        e for e in hooks.get("PostToolUse", [])
        if not any(HOOK_NAME in (h.get("command") or "") for h in e.get("hooks", []))
    ]
    entries.append({"matcher": "Read", "hooks": [{"type": "command", "command": command}]})
    hooks["PostToolUse"] = entries
    return settings


def main(argv: list[str]) -> int:
    if argv[:1] == ["--install"]:
        settings_path = Path(argv[1]).expanduser()
        command = argv[2]
        data = json.loads(settings_path.read_text()) if settings_path.exists() else {}
        settings_path.write_text(json.dumps(merge_settings(data, command), indent=2) + "\n")
        print(f"skill-load hook registered in {settings_path}")
        return 0
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return 0
    return handle(payload if isinstance(payload, dict) else {})


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
