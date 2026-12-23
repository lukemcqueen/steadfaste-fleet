#!/usr/bin/env python3
"""The Claude Code adapter of the write gate (claude-code/write-gate-hook.py).

It must hand each tool's payload to the shared gate unchanged in meaning, block when the gate
gives no answer, and hold no policy of its own.
"""
from __future__ import annotations

import importlib.util
import io
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
HOOK_PY = REPO / "ops/install/harnesses/claude-code/write-gate-hook.py"
_spec = importlib.util.spec_from_file_location("claude_write_gate_hook", HOOK_PY)
HOOK = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(HOOK)

# The PreToolUse payload shape Claude Code 2.1 sends (docs/evidence/write-gate-claude-code-probe-*).
BASE = {"session_id": "s", "transcript_path": "/t.jsonl", "cwd": "/work/repo",
        "permission_mode": "default", "hook_event_name": "PreToolUse", "tool_use_id": "toolu_1"}
SHELL = {"harness": "claude-code", "cwd": "/work/repo", "kind": "shell"}
FILE = {"harness": "claude-code", "cwd": "/work/repo", "kind": "write"}


def _core(tmp_path: Path, body: str) -> Path:
    """A stand-in gate; it records the event it was given."""
    core = tmp_path / "write-gate.py"
    core.write_text("import json, sys, time\nevent = json.load(sys.stdin)\n"
                    f"open({str(tmp_path / 'event.json')!r}, 'w').write(json.dumps(event))\n" + body)
    return core


def _answer(tmp_path: Path, decision: str, message: str = "") -> Path:
    return _core(tmp_path, f"print(json.dumps({{'decision': {decision!r}, 'reason': 'r', "
                           f"'repo': None, 'message': {message!r}}}))\n")


def _hook(core: Path, stdin: str):
    return subprocess.run([sys.executable, str(HOOK_PY), "--core", str(core)], input=stdin,
                          text=True, capture_output=True, timeout=60)


@pytest.mark.parametrize("tool,tool_input,event", [
    ("Bash", {"command": "rm x", "description": "Remove x"}, {**SHELL, "command": "rm x"}),
    ("Write", {"file_path": "/a/b", "content": "c"}, {**FILE, "paths": ["/a/b"]}),
    ("Edit", {"file_path": "/a/b", "old_string": "x", "new_string": "y", "replace_all": False},
     {**FILE, "paths": ["/a/b"]}),
    ("MultiEdit", {"file_path": "/a/b", "edits": []}, {**FILE, "paths": ["/a/b"]}),
    ("NotebookEdit", {"notebook_path": "/a/n.ipynb", "new_source": "1"},
     {**FILE, "paths": ["/a/n.ipynb"]}),
    ("Write", {"content": "no path"}, {**FILE, "paths": []}),
])
def test_payload_becomes_the_normalized_event(tmp_path, tool, tool_input, event):
    core = _answer(tmp_path, "deny", "because")
    r = _hook(core, json.dumps({**BASE, "tool_name": tool, "tool_input": tool_input}))
    assert r.returncode == 0, r.stderr
    assert json.loads((tmp_path / "event.json").read_text()) == event
    assert json.loads(r.stdout)["hookSpecificOutput"] == {
        "hookEventName": "PreToolUse", "permissionDecision": "deny",
        "permissionDecisionReason": "because"}


def test_matcher_covers_exactly_the_translated_tools():
    tools = HOOK.MATCHER.split("|")
    assert set(tools) == {"Bash", *HOOK.PATH_FIELD}
    assert all(HOOK.to_event({**BASE, "tool_name": t, "tool_input": {}}) for t in tools)


def test_allow_is_silent(tmp_path):
    """Printing an "allow" decision would skip the user's own permission prompt."""
    r = _hook(_answer(tmp_path, "allow"), json.dumps(
        {**BASE, "tool_name": "Bash", "tool_input": {"command": "ls"}}))
    assert (r.returncode, r.stdout) == (0, "")


@pytest.mark.parametrize("tool", ["Read", "Grep", "WebFetch", "mcp__loop-governance__begin_change"])
def test_other_tools_never_reach_the_gate(tmp_path, tool):
    r = _hook(tmp_path / "missing.py", json.dumps({**BASE, "tool_name": tool, "tool_input": {}}))
    assert (r.returncode, r.stdout) == (0, "")


@pytest.mark.parametrize("body", [
    "sys.exit(2)", "sys.exit(1)", "raise RuntimeError('x')", "print('not json')", "print('{}')",
    "print('[]')", "print(json.dumps({'decision': 'maybe'}))", "", "print(json.dumps({'decision': 'deny'}))"])
def test_no_usable_answer_blocks(tmp_path, body):
    r = _hook(_core(tmp_path, body + "\n"),
              json.dumps({**BASE, "tool_name": "Write", "tool_input": {"file_path": "/a"}}))
    assert r.returncode == 2 and r.stdout == "" and "failed closed" in r.stderr


def test_missing_core_blocks(tmp_path):
    r = _hook(tmp_path / "missing.py",
              json.dumps({**BASE, "tool_name": "Bash", "tool_input": {"command": "ls"}}))
    assert r.returncode == 2 and "failed closed" in r.stderr


@pytest.mark.parametrize("stdin", ["", "{not json", "[]", '"x"'])
def test_garbage_payload_blocks(tmp_path, stdin):
    assert _hook(_answer(tmp_path, "allow"), stdin).returncode == 2


def test_hanging_core_raises_in_time(tmp_path):
    with pytest.raises(subprocess.TimeoutExpired):
        HOOK.run_core({}, _core(tmp_path, "time.sleep(30)\n"), timeout=1)


def test_timeouts_nest():
    """gate worst case < this hook's wait < Claude Code's own hook timeout."""
    src = (REPO / "ops/scripts/lib/write-gate.py").read_text()
    limits = [float(re.search(rf"^{n} = ([\d.]+)", src, re.M).group(1))
              for n in ("CLASSIFY_TIMEOUT", "LOCK_TIMEOUT")]
    assert sum(limits) < HOOK.CORE_TIMEOUT < HOOK.HOOK_TIMEOUT


def test_real_core_end_to_end(tmp_path):
    """The repo's own gate: a write under no repo passes, a pathless one is refused."""
    core = REPO / "ops/scripts/lib/write-gate.py"
    payload = {**BASE, "tool_name": "Write", "tool_input": {"file_path": str(tmp_path / "x")}}
    r = _hook(core, json.dumps(payload))
    assert (r.returncode, r.stdout) == (0, ""), r.stderr
    r = _hook(core, json.dumps({**payload, "tool_input": {}}))
    assert "CANNOT DETERMINE THE REPO" in r.stdout


# ── registration ─────────────────────────────────────────────────────────────

def test_install_is_idempotent_and_keeps_other_hooks(tmp_path):
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    others = [
        {"matcher": "Bash", "hooks": [{"type": "command", "command": "py no-verify-hook.py || exit 2"}]},
        {"matcher": "Read", "hooks": [{"type": "command", "command": "py session-store-hook.py || exit 2"}]},
    ]
    shared = {"matcher": "Bash", "hooks": [
        {"type": "command", "command": "py /old/write-gate-hook.py || exit 2"},
        {"type": "command", "command": "mine.sh"}]}
    settings.write_text(json.dumps({"theme": "dark", "hooks": {
        "PreToolUse": [*others, shared], "PostToolUse": [{"matcher": "Edit", "hooks": []}]}}))
    command = "py /new/write-gate-hook.py || exit 2"
    for _ in range(2):
        assert HOOK.main(["--install", str(settings), command]) == 0
    data = json.loads(settings.read_text())
    assert data["theme"] == "dark" and data["hooks"]["PostToolUse"] == [{"matcher": "Edit", "hooks": []}]
    assert data["hooks"]["PreToolUse"] == [
        *others, {"matcher": "Bash", "hooks": [{"type": "command", "command": "mine.sh"}]},
        {"matcher": HOOK.MATCHER, "hooks": [{"type": "command", "command": command, "timeout": 30}]}]


def test_install_creates_a_missing_settings_file(tmp_path):
    settings = tmp_path / "new" / "settings.json"
    assert HOOK.main(["--install", str(settings), "c"]) == 0
    assert len(json.loads(settings.read_text())["hooks"]["PreToolUse"]) == 1


def test_deployment_wiring_present():
    update = (REPO / "ops/scripts/fleet-update.sh").read_text()
    for src, dst in (("ops/scripts/lib/write-gate.py", "scripts/lib/write-gate.py"),
                     ("ops/install/harnesses/claude-code/write-gate-hook.py",
                      "harnesses/claude-code/write-gate-hook.py")):
        assert re.search(rf'^register "{re.escape(src)}"\s+"\$\{{FLEET_DEPLOY_HOME\}}/{re.escape(dst)}"$',
                         update, re.M), src
    assert HOOK.CORE == Path.home() / ".steadfaste-fleet/scripts/lib/write-gate.py"


# ── drift: a translator, not a second policy ─────────────────────────────────

POLICY_WORDS = ["read_only", "sanctioned", "db_mutation", "check_repo_lock", "other_locks",
                "loop-gov", "begin_change", "FLEET_SESSION_REPO", "locks.json", ".git\"",
                "git status", "GOVERNANCE LOCK REQUIRED"]


def _policy_in(source: str) -> list:
    return [word for word in POLICY_WORDS if word in source]


def test_adapter_holds_no_policy():
    assert _policy_in(HOOK_PY.read_text()) == []


def test_the_drift_guard_can_fail():
    assert _policy_in((REPO / "ops/scripts/lib/write-gate.py").read_text())


def test_handle_defaults_to_the_deployed_core():
    assert HOOK.handle.__defaults__ == (HOOK.CORE,)
    assert HOOK.handle({"tool_name": "Read"}, io.StringIO()) == 0
