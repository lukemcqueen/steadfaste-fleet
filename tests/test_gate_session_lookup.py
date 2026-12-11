"""The commit gates judge the committer by the committer's own session.

They used to take the first lock whose repo folder had the same name, so any
other agent's (or a leftover) lock decided whether a commit passed (2026-12-11).
"""

import ast
import importlib.util
import json
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

MINE = "sess_claude_session_mine"
PEER = "sess_session_key_fleet-pi-1"
SHARED = "sess_0f3a9c5d21be"  # per-repo id: a harness whose MCP server gets no session variable


def load():
    spec = importlib.util.spec_from_file_location(
        "reflexion_check_lookup", REPO / "ops" / "scripts" / "reflexion-check.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def gate(tmp_path, monkeypatch):
    module = load()
    module.GOV_DIR = tmp_path / "state"
    module.GOV_DIR.mkdir()
    monkeypatch.delenv("HERMES_SESSION_ID", raising=False)
    root = tmp_path / "proj"
    root.mkdir()
    module.repo_root = lambda: root

    def lock(session, path=str(root), slug="proj", beat="2026-01-01T00:00:00Z"):
        (module.GOV_DIR / f".governance-{session}.json").write_text(json.dumps(
            {"session_id": session, "repo_slug": slug, "repo_path": path, "heartbeat_at": beat}))

    def ask(**kwargs):
        return module.active_session_id("proj", **kwargs)

    return module, lock, ask, root


@pytest.mark.parametrize("require_own", [True, False])
def test_my_lock_wins_over_a_peers(gate, monkeypatch, require_own):
    _, lock, ask, _ = gate
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "mine")
    lock(PEER, path="", beat="2026-02-01T00:00:00Z")
    lock("local-stray", path="", beat="2026-03-01T00:00:00Z")
    lock(MINE)
    assert ask(require_own=require_own) == MINE


def test_without_my_own_lock_a_peers_is_never_borrowed(gate, monkeypatch):
    _, lock, ask, _ = gate
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "mine")
    lock(PEER)
    lock("local-stray", path="")
    # fleet repo: refused outright. Elsewhere: judged on my own evidence, never skipped.
    assert ask(require_own=True) == ""
    assert ask(require_own=False) == MINE


def test_a_shared_id_lock_on_this_tree_still_counts(gate, monkeypatch):
    """Codex gives its shell a session id but not its MCP server."""
    _, lock, ask, _ = gate
    monkeypatch.setenv("CODEX_SESSION_ID", "c1")
    lock(PEER)
    lock(SHARED)
    assert ask(require_own=True) == SHARED


@pytest.mark.parametrize("other", ["20260101_hermes", "cron_job1_20260101", "bg_job1_2", "local-abc"])
def test_somebody_elses_unprefixed_lock_is_not_a_shared_one(gate, monkeypatch, other):
    _, lock, ask, _ = gate
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "mine")
    lock(other)
    assert ask(require_own=True) == ""
    assert ask(require_own=False) == MINE


def test_the_shared_shape_is_the_one_the_server_mints(gate):
    module, _, _, _ = gate
    server = (REPO / "mcp-servers" / "loop-gov-mcp.py").read_text()
    assert 'f"sess_{uuid.uuid4().hex[:12]}"' in server
    assert module.SHARED_SESSION_ID.fullmatch("sess_" + "a1" * 6)


def test_no_locks_means_no_session(gate, monkeypatch):
    _, _, ask, _ = gate
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "mine")
    assert ask(require_own=False) == ""


def test_hermes_and_gateway_identities_are_recognised(gate, monkeypatch):
    _, lock, ask, _ = gate
    lock(PEER)
    lock("20260101_hermes")
    monkeypatch.setenv("HERMES_SESSION_ID", "20260101_hermes")
    assert ask(require_own=True) == "20260101_hermes"
    monkeypatch.delenv("HERMES_SESSION_ID")
    monkeypatch.setenv("FLEET_SESSION_KEY", "fleet-pi-1")
    assert ask(require_own=True) == PEER


def test_a_worktree_lock_is_found_by_path(gate, monkeypatch):
    _, lock, ask, root = gate
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "mine")
    lock(MINE, path=str(root), slug="main-checkout-name")
    assert ask(require_own=True) == MINE


def test_an_unidentified_shell_gets_the_lock_on_this_tree(gate):
    """No session variable at all: still a deterministic answer, still judged."""
    _, lock, ask, _ = gate
    lock("cron_job_1_1", beat="2026-05-01T00:00:00Z")
    lock("local-elsewhere", path="/somewhere/else/proj", beat="2026-04-01T00:00:00Z")
    lock(SHARED, beat="2026-01-01T00:00:00Z")
    assert ask() == SHARED


def _body(path, name):
    """A function's code without its name or docstring."""
    tree = ast.parse(path.read_text())
    node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
    body = node.body[1:] if ast.get_docstring(node) else node.body
    return [ast.dump(part) for part in [node.args, *body]]


def test_identity_rules_match_the_governance_server():
    """The server names the lock; the gate must derive the same name."""
    server = REPO / "mcp-servers" / "loop-gov-mcp.py"
    sources = next(
        ast.literal_eval(n.value) for n in ast.parse(server.read_text()).body
        if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "_ENV_SESSION_ID_SOURCES")
    assert load().SESSION_ENV == sources
    assert _body(REPO / "ops" / "scripts" / "reflexion-check.py", "_sanitise") == _body(
        server, "_sanitise_session_component")
