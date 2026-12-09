"""fleet-doctor check_claude_usage_defaults (operator 2026-12-09, task_event #472)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
if str(_REPO / "ops" / "scripts" / "manage") not in sys.path:
    sys.path.insert(0, str(_REPO / "ops" / "scripts" / "manage"))

from fleet_doctor import checks  # noqa: E402
from fleet_doctor.results import Results  # noqa: E402

DENY = list(checks._USAGE_DENY_RULES)
GOOD = {"model": "opusplan", "env": {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "200000",
                                     "CLAUDE_CODE_SUBAGENT_MODEL": "sonnet"},
        "permissions": {"deny": DENY}}


def _run(monkeypatch, tmp_path, settings=None, claude=None, user_mcp=None, project_mcp=None,
         home_md=None, repo_md=None):
    home, repo = tmp_path / "home", tmp_path / "repo"
    (home / ".claude").mkdir(parents=True)
    repo.mkdir()
    if settings is not None:
        (home / ".claude" / "settings.json").write_text(json.dumps(settings))
    if user_mcp is not None:
        (home / ".claude.json").write_text(json.dumps({"mcpServers": user_mcp}))
    elif settings is not None:
        # A host where Claude Code has run has ~/.claude.json — part of the shared
        # presence rule (checks.claude_code_present, cycle 12108).
        (home / ".claude.json").write_text("{}")
    if project_mcp is not None:
        (repo / ".mcp.json").write_text(json.dumps({"mcpServers": project_mcp}))
    if home_md is not None:
        (home / ".claude" / "CLAUDE.md").write_text(home_md)
    if repo_md is not None:
        (repo / "CLAUDE.md").write_text(repo_md)
    monkeypatch.setattr(checks, "HOME", home)
    monkeypatch.setattr(checks, "FLEET_REPO", repo)
    monkeypatch.setattr(checks.shutil, "which", lambda n: claude)
    monkeypatch.setenv("MCP_CLI_FALLBACK_DIRS", "")  # no host /opt/homebrew/bin/claude
    res = Results()
    checks.check_claude_usage_defaults(res)
    return {c["name"]: c for c in res.checks}


def test_silent_without_claude(monkeypatch, tmp_path):
    assert _run(monkeypatch, tmp_path) == {}


def test_pass_with_defaults(monkeypatch, tmp_path):
    r = _run(monkeypatch, tmp_path, GOOD)
    assert r["Claude usage defaults"]["status"] == "PASS"


def test_pass_notes_explicit_model(monkeypatch, tmp_path):
    r = _run(monkeypatch, tmp_path, dict(GOOD, model="sonnet"))
    c = r["Claude usage defaults"]
    assert c["status"] == "PASS" and "sonnet" in c["detail"]


def test_warn_no_model_no_window(monkeypatch, tmp_path):
    r = _run(monkeypatch, tmp_path, {"permissions": {"deny": DENY}})
    assert r["Claude usage defaults"]["status"] == "WARN"
    assert "install-claude-usage-defaults.sh" in r["Claude usage defaults"]["fix"]


def test_warn_window_too_large(monkeypatch, tmp_path):
    s = dict(GOOD, env={"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "1000000"})
    assert _run(monkeypatch, tmp_path, s)["Claude usage defaults"]["status"] == "WARN"


def test_warn_missing_deny_rules_listed(monkeypatch, tmp_path):
    s = dict(GOOD, permissions={"deny": [r for r in DENY if r != "Read(uv.lock)"]})
    c = _run(monkeypatch, tmp_path, s)["Claude usage defaults"]
    assert c["status"] == "WARN" and "Read(uv.lock)" in c["detail"]


def test_warn_big_claude_md(monkeypatch, tmp_path):
    r = _run(monkeypatch, tmp_path, GOOD, home_md="x\n" * 201, repo_md="x\n" * 10)
    c = r["Claude CLAUDE.md size"]
    assert c["status"] == "WARN" and "201 lines" in c["detail"]
    assert "keep it short" in c["fix"]


def test_no_size_warn_when_short(monkeypatch, tmp_path):
    r = _run(monkeypatch, tmp_path, GOOD, home_md="x\n" * 200, repo_md="x\n")
    assert "Claude CLAUDE.md size" not in r


def test_warn_mcp_name_in_two_scopes_with_different_commands(monkeypatch, tmp_path):
    r = _run(monkeypatch, tmp_path, GOOD,
             user_mcp={"tasks": {"command": "/a/python", "args": ["x.py"]}, "same": {"command": "p"}},
             project_mcp={"tasks": {"command": "/b/python", "args": ["x.py"]}, "same": {"command": "p"}})
    c = r["Claude MCP servers"]
    assert c["status"] == "WARN" and "tasks" in c["detail"] and "same" not in c["detail"]


def test_info_counts_mcp_servers(monkeypatch, tmp_path):
    r = _run(monkeypatch, tmp_path, GOOD,
             user_mcp={"a": {"command": "p"}, "same": {"command": "p"}},
             project_mcp={"b": {"command": "q"}, "same": {"command": "p"}})
    c = r["Claude MCP servers"]
    assert c["status"] == "INFO" and c["detail"].startswith("3 ")


def test_warn_subagent_model_missing(monkeypatch, tmp_path):
    """Operator 2026-12-09: fleet Claude agents run subagents on Sonnet."""
    s = dict(GOOD, env={"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "200000"})
    c = _run(monkeypatch, tmp_path, s)["Claude usage defaults"]
    assert c["status"] == "WARN" and "CLAUDE_CODE_SUBAGENT_MODEL" in c["detail"]


def test_pass_with_user_subagent_model(monkeypatch, tmp_path):
    s = dict(GOOD, env={"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "200000",
                        "CLAUDE_CODE_SUBAGENT_MODEL": "haiku"})
    assert _run(monkeypatch, tmp_path, s)["Claude usage defaults"]["status"] == "PASS"
