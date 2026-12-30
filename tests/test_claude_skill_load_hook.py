#!/usr/bin/env python3
"""Claude Code records its SKILL.md reads for the reflexion gate (2026-12-03).

Pi records a skill load by a harness extension (pi/extensions/fleet-context.ts):
every real `read` of `<dir>/<skill>/SKILL.md` is written to the store under the
governance session id, and the gate's predicate matches that shape
(store.py loaded_skill, `e.tool_name = 'read' AND content LIKE '%/<skill>/SKILL.md%'`).
Claude Code had no equivalent, so a Claude session that read every always-skill
was still refused "'task-orient' not loaded this session" at commit time.

The hook is the harness half: it fires on Claude Code's PostToolUse for Read,
so the record comes from the harness observing a real read — the agent never
attests for itself. Contract under test:
  * Read of .../<skill>/SKILL.md  -> one event: tool_name='read', content={'path': ...},
    session_key = the gate's effective_session_id
  * Read of any other file / any other tool -> nothing recorded
  * session id unresolvable -> nothing recorded, reported on stderr, exit 0
    (a PostToolUse hook must never break the tool call it observes)
  * the installer merge is idempotent and preserves existing hooks

Run: ~/.steadfaste-fleet/venv/bin/python -m pytest tests/test_claude_skill_load_hook.py -q
"""
from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
HOOK = REPO / "ops" / "install" / "harnesses" / "claude-code" / "skill-load-hook.py"


def _load():
    spec = importlib.util.spec_from_file_location("claude_skill_load_hook_t", HOOK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _payload(tool="Read", path="/x/skills/workflow/task-orient/SKILL.md", sid="abc-123"):
    return {"session_id": sid, "hook_event_name": "PostToolUse", "tool_name": tool,
            "tool_input": {"file_path": path}, "cwd": "/tmp"}


def _run(mod, payload, resolve=lambda sid, cwd: f"sess_claude_session_{sid}"):
    calls, err = [], io.StringIO()
    rc = mod.handle(payload, resolve=resolve, record=lambda **kw: calls.append(kw), err=err)
    return rc, calls, err.getvalue()


def test_skill_read_is_recorded_under_the_gate_session_key():
    mod = _load()
    rc, calls, _ = _run(mod, _payload())
    assert rc == 0
    assert calls == [{"tool_name": "read",
                      "content": {"path": "/x/skills/workflow/task-orient/SKILL.md"},
                      "session_key": "sess_claude_session_abc-123"}]


def test_recorded_shape_matches_the_store_predicate():
    """The store's read predicate is `%/<skill>/SKILL.md%` over content::text with
    tool_name='read' (ops/services/mycortex-mem/store.py loaded_skill). Pin both
    halves here against the live source so a drift on either side fails."""
    src = (REPO / "ops" / "services" / "mycortex-mem" / "store.py").read_text()
    assert "e.tool_name = 'read' AND e.content::text LIKE" in src
    assert "f'%/{_like_escape(skill)}/SKILL.md%'" in src
    mod = _load()
    _, calls, _ = _run(mod, _payload())
    text = json.dumps(calls[0]["content"])
    assert calls[0]["tool_name"] == "read" and "/task-orient/SKILL.md" in text


@pytest.mark.parametrize("payload", [
    _payload(path="/x/skills/workflow/task-orient/README.md"),
    _payload(path="/x/SKILL.md.bak"),
    _payload(path="SKILL.md"),            # no skill directory to name
    _payload(tool="Write"),
    _payload(tool="Edit"),
    {"session_id": "s", "tool_name": "Read", "tool_input": {}},
    {},
])
def test_non_skill_reads_and_other_tools_record_nothing(payload):
    mod = _load()
    rc, calls, _ = _run(mod, payload)
    assert rc == 0 and calls == []


def test_unresolvable_session_records_nothing_and_says_so():
    mod = _load()
    rc, calls, err = _run(mod, _payload(), resolve=lambda sid, cwd: "")
    assert rc == 0 and calls == []
    assert "NOT RECORDED" in err


def test_record_failure_is_reported_not_raised():
    mod = _load()
    err = io.StringIO()

    def boom(**kw):
        raise RuntimeError("store down")

    rc = mod.handle(_payload(), resolve=lambda s, c: "k", record=boom, err=err)
    assert rc == 0 and "FAILED" in err.getvalue() and "store down" in err.getvalue()


def test_install_merge_is_idempotent_and_keeps_existing_hooks():
    mod = _load()
    existing = {"model": "x", "hooks": {"Stop": [{"hooks": [{"type": "command",
                                                           "command": "notify"}]}]}}
    cmd = "/py /h/skill-load-hook.py"
    once = mod.merge_settings(json.loads(json.dumps(existing)), cmd)
    twice = mod.merge_settings(json.loads(json.dumps(once)), cmd)
    assert once == twice
    assert once["model"] == "x" and once["hooks"]["Stop"] == existing["hooks"]["Stop"]
    entries = once["hooks"]["PostToolUse"]
    assert [e["matcher"] for e in entries] == ["Read"]
    assert entries[0]["hooks"] == [{"type": "command", "command": cmd}]


def test_install_merge_replaces_a_stale_path_for_the_same_hook():
    mod = _load()
    old = mod.merge_settings({}, "/old/py /old/skill-load-hook.py")
    new = mod.merge_settings(old, "/py /new/skill-load-hook.py")
    cmds = [h["command"] for e in new["hooks"]["PostToolUse"] for h in e["hooks"]]
    assert cmds == ["/py /new/skill-load-hook.py"]


def test_session_identity_contract_the_hook_parses(monkeypatch, tmp_path):
    """ADV-11129-4: the hook keys events to loop-gov's `session_identity`
    `effective_session_id`. Drive the REAL handler (mcp-servers/loop-gov-mcp.py
    _session_identity) in a throwaway HOME with a Claude session id and assert the
    key the hook reads is present and is the Claude-derived id."""
    pytest.importorskip("mcp")
    import subprocess

    spec = importlib.util.spec_from_file_location(
        "loop_gov_identity_t", REPO / "mcp-servers" / "loop-gov-mcp.py")
    gov = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gov)
    home = tmp_path / "home"
    proj = home / "projects" / "p"
    proj.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=proj, check=True)
    (home / "steadfaste-fleet").mkdir()
    state = home / ".steadfaste-fleet" / "state"
    state.mkdir(parents=True)
    gov.HOME = home
    gov.SESSION_FILE = home / ".hermes" / "session.id"
    gov.GOVERNANCE_STATE_DIR = state
    gov.LOOP_DB = home / ".steadfaste-fleet" / "data" / "loop-governance.db"
    gov._PROCESS_SESSION_ID = ""
    monkeypatch.chdir(proj)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "hook-contract-1")
    for k in ("FLEET_SESSION_KEY", "HERMES_SESSION_ID", "CLAUDE_SESSION_ID"):
        monkeypatch.delenv(k, raising=False)
    text = gov._session_identity({}).content[0].text
    body = json.loads(text[text.index("{"):])
    assert body["effective_session_id"] == "sess_claude_session_hook-contract-1", body


def _gate():
    spec = importlib.util.spec_from_file_location(
        "reflexion_check_t", REPO / "ops" / "scripts" / "reflexion-check.py")
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(REPO / "ops" / "scripts"))
    spec.loader.exec_module(mod)
    return mod


def test_after_clear_the_read_is_recorded_where_the_gate_looks(monkeypatch):
    """The lock still names the pre-/clear id, so session_identity returns it. The
    gate reads under the CURRENT id; the hook must write there, or every commit
    after /clear is refused 'task-orient not loaded'."""
    old = "sess_claude_session_old-before-clear"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "76b8409c-new")
    mod = _load()
    _, calls, _ = _run(mod, _payload(sid="76b8409c-new"), resolve=lambda sid, cwd: old)
    written = calls[0]["session_key"]
    assert written == "sess_claude_session_76b8409c-new"
    assert written == _gate().evidence_session_id(old)      # the writer and the checker agree


def test_a_lock_keyed_to_this_context_is_left_alone():
    mod = _load()
    _, calls, _ = _run(mod, _payload(sid="abc-123"))
    assert calls[0]["session_key"] == "sess_claude_session_abc-123"


def test_a_non_claude_key_is_never_rewritten():
    mod = _load()
    _, calls, _ = _run(mod, _payload(sid="abc-123"), resolve=lambda sid, cwd: "sess_pi_xyz")
    assert calls[0]["session_key"] == "sess_pi_xyz"


@pytest.mark.parametrize("lock_id, shell_id", [
    ("9af7739e-resumed-original", "76b8409c-resumed-new"),   # `claude --resume`: new shell id, old lock
    ("old-before-clear", "new-after-clear"),                  # `/clear`
    ("same-context", "same-context"),                         # nothing changed
])
def test_writer_and_gate_agree_on_the_key_in_every_session_shape(monkeypatch, lock_id, shell_id):
    """The koscap report: skills read, commit still 'not loaded', because the hook filed the
    read under the lock's id and the gate looked under the shell's. Whatever the shape of
    the session, the key the hook writes must be the key the gate reads."""
    label = "sess_claude_session_"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", shell_id)
    mod = _load()
    _, calls, _ = _run(mod, _payload(sid=shell_id), resolve=lambda sid, cwd: label + lock_id)
    assert calls[0]["session_key"] == _gate().evidence_session_id(label + lock_id)


def test_the_agreement_check_can_fail(monkeypatch):
    """Negative control: with the rewrite removed (the pre-fix hook), the resumed shape disagrees."""
    label = "sess_claude_session_"
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "76b8409c-resumed-new")
    mod = _load()
    monkeypatch.setattr(mod, "gate_key", lambda effective, session_id: effective)
    _, calls, _ = _run(mod, _payload(sid="76b8409c-resumed-new"),
                       resolve=lambda sid, cwd: label + "9af7739e-resumed-original")
    assert calls[0]["session_key"] != _gate().evidence_session_id(label + "9af7739e-resumed-original")


@pytest.mark.parametrize("covering, expected", [
    ("local-" + "a" * 64, "own"),              # the 2026-12-30 report: a peer's lock
    ("sess_claude_session_peer", "own"),
    ("sess_pi_xyz", "own"),
    ("sess_0123456789ab", "covering"),         # unnamed, shared lock on this tree
    ("sess_claude_session_me", "covering"),    # its own lock
])
def test_reads_are_filed_where_the_gate_looks_when_a_lock_covers_the_checkout(
        monkeypatch, tmp_path, covering, expected):
    """Drive the REAL gate over a real lock file: the hook must pick the same id,
    and never another named session's."""
    own = "sess_claude_session_me"
    gate = _gate()
    repo = tmp_path / "repo"
    repo.mkdir()
    state = tmp_path / "state"
    state.mkdir()
    (state / ".governance-x.json").write_text(json.dumps(
        {"session_id": covering, "repo_slug": "repo", "repo_path": str(repo)}))
    monkeypatch.setattr(gate, "GOV_DIR", state)
    monkeypatch.setattr(gate, "repo_root", lambda: repo)
    monkeypatch.setattr(gate, "harness_pid", lambda: 0)
    for var, _ in gate.SESSION_ENV:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "me")

    mod = _load()
    key = mod.evidence_key({"session_id": own, "effective_session_id": covering,
                            "lock_is_mine": covering == own})
    assert key == {"own": own, "covering": covering}[expected]
    assert key == gate.evidence_session_id(gate.active_session_id("repo"))


def test_the_shared_id_shape_is_the_gates():
    assert _load().SHARED_SESSION_ID.pattern == _gate().SHARED_SESSION_ID.pattern


def test_the_server_answer_is_resolved_through_evidence_key(monkeypatch):
    """The known-bad answer, through the real parsing path."""
    mod = _load()
    answer = {"session_id": "sess_claude_session_me", "lock_is_mine": False,
              "effective_session_id": "local-peer"}

    class Done:
        stdout = "DEBUG noise\n" + json.dumps(answer)

    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: Done)
    assert mod.resolve_session_key("me", "") == "sess_claude_session_me"
