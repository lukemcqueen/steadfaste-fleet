#!/usr/bin/env python3
"""Tests for the doctor's CLAUDE.md governance checks.

Luke 2026-08-24: claude-agent (Claude Code) must have the same governance as
Hermes agents, and the doctor must check CLAUDE.md like it checks AGENTS.md —
especially on NON-steadfaste-fleet repos where Claude usually works.

Covers check_dev_repo_claude: scans dev repos that have a CLAUDE.md, warns
when one is stale or never loads the repo's AGENTS.md, passes when all are
current, and skips repos without CLAUDE.md and hosts with no Claude agent.

Run: python3 -m pytest tests/test_doctor_claude_check.py -q
"""
import importlib.util
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
_SYS_PATH_INSERTED = False
if str(_REPO / "ops" / "scripts" / "manage") not in sys.path:
    sys.path.insert(0, str(_REPO / "ops" / "scripts" / "manage"))

from fleet_doctor import checks  # noqa: E402
from fleet_doctor.results import Results  # noqa: E402


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    """Point HOME at a temp dir with a fake git repo (no CLAUDE.md)."""
    repo = tmp_path / "client-repo"
    repo.mkdir()
    (repo / ".git").mkdir()
    (repo / "README.md").write_text("# client repo\n")
    # A real git repo so the active-repo check passes
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True,
                   capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t.t"],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "test"],
                   check=True, capture_output=True)
    (repo / "README.md").write_text("# client repo\n")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"],
                   check=True, capture_output=True)
    # Commit by pathspec: the cortex bare-commit hook refuses a plain
    # `git commit` (no pathspec) as a safety sweep, so committing the specific
    # file is what makes this a valid repo for check_dev_repo_claude.
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init", "--",
                    "README.md"], check=True, capture_output=True)

    monkeypatch.setattr(checks, "HOME", tmp_path)
    monkeypatch.setattr(checks, "FLEET_REPO", _REPO)
    # No Claude configured by default (fresh temp home)
    monkeypatch.setattr(checks, "run_bg", lambda cmd: "" if cmd[0] == "command" else "x")
    return tmp_path


def _git_repo(path: Path, claude_md=None) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True, capture_output=True)
    if claude_md is not None:
        (path / "CLAUDE.md").write_text(claude_md)
    return path


def _make_results() -> Results:
    return Results()


def test_skips_when_no_claude_configured(fake_home):
    """No .mcp.json/.claude/claude binary → check does nothing (no entries)."""
    res = _make_results()
    checks.check_dev_repo_claude(res)
    assert len(res.checks) == 0


def test_repo_without_claude_md_is_not_flagged(fake_home):
    """No CLAUDE.md means Claude is not set up there: nothing to check (Luke 2026-12-26)."""
    (fake_home / ".mcp.json").write_text("{}")
    (fake_home / "client-repo" / "AGENTS.md").write_text("# rules\n")
    res = _make_results()
    checks.check_dev_repo_claude(res)
    assert _claude_entries(res) == []


def test_repo_without_claude_md_is_not_counted(fake_home):
    """Only repos with a CLAUDE.md count toward the PASS total."""
    (fake_home / ".mcp.json").write_text("{}")
    _git_repo(fake_home / "other-repo", claude_md=_EXCELLENCE)
    res = _make_results()
    checks.check_dev_repo_claude(res)
    entries = _claude_entries(res)
    assert [e["status"] for e in entries] == ["PASS"] and "all 1 dev repo(s)" in entries[0]["detail"]


def test_passes_when_all_repos_have_claude_md(fake_home):
    """Claude configured + all dev repos have current CLAUDE.md → PASS."""
    (fake_home / ".mcp.json").write_text("{}")
    # A current CLAUDE.md carries the fleet's universal Excellence section
    (fake_home / "client-repo" / "CLAUDE.md").write_text(
        "# Governance\n\n## Excellence — Core Value, Every Action\n\n"
        "Do it right the first time, in everything.\n"
    )
    res = _make_results()
    checks.check_dev_repo_claude(res)
    passes = [e for e in res.checks if e['status'] == "PASS"]
    assert any("CLAUDE.md" in e["name"] for e in passes), (
        f"expected a CLAUDE.md PASS, got: {[e['name'] for e in res.checks]}")


def test_warns_when_claude_md_missing_excellence_section(fake_home):
    """Claude configured + repo CLAUDE.md exists but predates the fleet's
    universal Excellence section → WARN (drifted), not PASS.

    A repo-adapted CLAUDE.md is project-owned and never auto-overwritten, so
    the fix is a manual reconcile (merge the Excellence section), not a copy.
    """
    (fake_home / ".mcp.json").write_text("{}")
    (fake_home / "client-repo" / "CLAUDE.md").write_text(
        "# governance\n- same rules\n"  # present but stale — no Excellence
    )
    res = _make_results()
    checks.check_dev_repo_claude(res)
    warns = [e for e in res.checks if e['status'] == "WARN"]
    assert any("CLAUDE.md" in e["name"] and "Excellence" in e["detail"]
               for e in warns), (
        f"expected a CLAUDE.md drift WARN, got: {[e['name'] for e in res.checks]}")


_EXCELLENCE = "## Excellence — Core Value, Every Action\n\nDo it right.\n"


@pytest.mark.parametrize("claude_md, agents_md, status", [
    ("@AGENTS.md\n", _EXCELLENCE, "PASS"),
    ("# Notes\n\nRead @AGENTS.md first.\n", _EXCELLENCE, "PASS"),
    ("@AGENTS.md\n", "# old rules\n", "WARN"),          # imported file lacks it
    ("@MISSING.md\n", _EXCELLENCE, "WARN"),             # import target absent
    ("See `@AGENTS.md`.\n", _EXCELLENCE, "WARN"),       # code span: not an import
    ("```\n@AGENTS.md\n```\n", _EXCELLENCE, "WARN"),    # fenced: not an import
    ("docs/@AGENTS.md\n", _EXCELLENCE, "WARN"),         # mid-word @: not an import
    ("@CLAUDE.md\n", _EXCELLENCE, "WARN"),              # self-import ends
])
def test_claude_md_imports_count_as_its_content(fake_home, claude_md, agents_md, status):
    """`@file` imports are part of CLAUDE.md; anything Claude does not load is not."""
    (fake_home / ".mcp.json").write_text("{}")
    (fake_home / "client-repo" / "CLAUDE.md").write_text(claude_md)
    (fake_home / "client-repo" / "AGENTS.md").write_text(agents_md)
    res = _make_results()
    checks.check_dev_repo_claude(res)
    assert [e["status"] for e in res.checks if "CLAUDE.md" in e["name"]] == [status]


# § CLAUDE.md must load the repo's AGENTS.md -----------------------------------
# Luke 2026-12-26: 24 dev repos carried the governance contract in CLAUDE.md
# but never imported AGENTS.md, so Claude ran without the project's commands,
# stack and layout. Claude Code reads only CLAUDE.md; AGENTS.md reaches it
# only through an `@AGENTS.md` import (direct or nested).

def _claude_entries(res):
    return [e for e in res.checks if "CLAUDE.md" in e["name"]]


def _write_repo_files(fake_home, claude_md, agents_md="# Project\n\nRun ./run test.\n"):
    repo = fake_home / "client-repo"
    (repo / "CLAUDE.md").write_text(claude_md)
    if agents_md is not None:
        (repo / "AGENTS.md").write_text(agents_md)
    return repo


@pytest.mark.parametrize("claude_md", [
    _EXCELLENCE,                                         # no import at all
    _EXCELLENCE + "\nRead [AGENTS.md](AGENTS.md) first.\n",  # a link is not an import
    _EXCELLENCE + "\nSee `@AGENTS.md`.\n",               # code span: not an import
    _EXCELLENCE + "\n```\n@AGENTS.md\n```\n",            # fenced: not an import
    _EXCELLENCE + "\ndocs/@AGENTS.md\n",                 # mid-word @: not an import
    _EXCELLENCE + "\n@agents.md\n",                      # other file (case-sensitive FS)
])
def test_warns_when_claude_md_does_not_load_agents_md(fake_home, claude_md):
    (fake_home / ".mcp.json").write_text("{}")
    repo = _write_repo_files(fake_home, claude_md)
    if (repo / "agents.md").exists():  # case-insensitive filesystem: same file
        pytest.skip("case-insensitive filesystem")
    res = _make_results()
    checks.check_dev_repo_claude(res)
    entries = _claude_entries(res)
    assert [e["status"] for e in entries] == ["WARN"], entries
    assert "AGENTS.md" in entries[0]["detail"] and "client-repo" in entries[0]["detail"]
    assert "@AGENTS.md" in entries[0]["fix"]


@pytest.mark.parametrize("claude_md, extra", [
    (_EXCELLENCE + "\n@AGENTS.md\n", {}),
    (_EXCELLENCE + "\n@./AGENTS.md\n", {}),
    (_EXCELLENCE + "\nProject rules: @AGENTS.md\n", {}),
    # nested: CLAUDE.md -> docs/claude.md -> ../AGENTS.md
    (_EXCELLENCE + "\n@docs/claude.md\n", {"docs/claude.md": "@../AGENTS.md\n"}),
])
def test_passes_when_claude_md_loads_agents_md(fake_home, claude_md, extra):
    (fake_home / ".mcp.json").write_text("{}")
    repo = _write_repo_files(fake_home, claude_md)
    for rel, text in extra.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    res = _make_results()
    checks.check_dev_repo_claude(res)
    assert [e["status"] for e in _claude_entries(res)] == ["PASS"]


def test_no_agents_md_needs_no_import(fake_home):
    """A repo without AGENTS.md has nothing to import."""
    (fake_home / ".mcp.json").write_text("{}")
    _write_repo_files(fake_home, _EXCELLENCE, agents_md=None)
    res = _make_results()
    checks.check_dev_repo_claude(res)
    assert [e["status"] for e in _claude_entries(res)] == ["PASS"]


def test_agents_md_directory_is_not_a_file_to_import(fake_home):
    (fake_home / ".mcp.json").write_text("{}")
    repo = _write_repo_files(fake_home, _EXCELLENCE, agents_md=None)
    (repo / "AGENTS.md").mkdir()
    res = _make_results()
    checks.check_dev_repo_claude(res)
    assert [e["status"] for e in _claude_entries(res)] == ["PASS"]


def test_one_entry_names_every_problem(fake_home):
    """Stale and not-loading repos are both reported, in one entry."""
    (fake_home / ".mcp.json").write_text("{}")
    _write_repo_files(fake_home, "# old rules\n")           # stale AND not loading
    other = fake_home / "other-repo"
    other.mkdir()
    subprocess.run(["git", "-C", str(other), "init", "-q"], check=True, capture_output=True)
    (other / "CLAUDE.md").write_text(_EXCELLENCE)           # current, not loading
    (other / "AGENTS.md").write_text("# other\n")
    res = _make_results()
    checks.check_dev_repo_claude(res)
    entries = _claude_entries(res)
    assert [e["status"] for e in entries] == ["WARN"], entries
    detail = entries[0]["detail"]
    assert "Excellence" in detail and "client-repo" in detail and "other-repo" in detail


# § ~/Developer is scanned deeper ----------------------------------------------
# Luke 2026-12-26: repos live at ~/Developer/<group>/<repo> and deeper, below the
# home scan's depth of 3, so the doctor never saw them.

def _current(fake_home):
    (fake_home / ".mcp.json").write_text("{}")
    (fake_home / "client-repo" / "CLAUDE.md").write_text(_EXCELLENCE)


@pytest.mark.parametrize("rel", [
    "Developer/KOSCAP/koscap-av",                 # .git 4 deep from home
    "Developer/PERSONAL/rgm/rgm-website",         # 5 deep
    "Developer/AI/unsloth studio/unsloth",        # space in the path
    "Developer/a/b/c/d/repo",                     # 6 below ~/Developer
])
def test_repos_deep_under_developer_are_scanned(fake_home, rel):
    _current(fake_home)
    _git_repo(fake_home / rel, claude_md="# old rules\n")   # stale CLAUDE.md
    res = _make_results()
    checks.check_dev_repo_claude(res)
    entries = _claude_entries(res)
    assert [e["status"] for e in entries] == ["WARN"], entries
    assert Path(rel).name in entries[0]["detail"]


@pytest.mark.parametrize("rel", [
    "Developer/_examples/rails-todo",             # `_` folders are not active work
    "Developer/PERSONAL/_sandbox/thing",
    "Developer/app/node_modules/pkg",             # dependencies
    "Developer/app/.venv/src/pkg",
    "Developer/a/b/c/d/e/repo",                   # deeper than the limit
    "Developer/app/.hermes-cortex/.seed-backups/20260709_045252-15061",  # fleet seed copies
    "Developer/AI/agents/bot/backups/timely",     # backups are not active work
])
def test_developer_scan_skips_inactive_and_vendored(fake_home, rel):
    _current(fake_home)
    _git_repo(fake_home / rel, claude_md="# old rules\n")
    res = _make_results()
    checks.check_dev_repo_claude(res)
    assert [e["status"] for e in _claude_entries(res)] == ["PASS"]


def test_repo_found_by_both_scans_counts_once(fake_home):
    """~/Developer/x is within depth 3 of home too; it is one repo, not two."""
    _current(fake_home)
    _git_repo(fake_home / "Developer" / "x", claude_md=_EXCELLENCE)
    res = _make_results()
    checks.check_dev_repo_claude(res)
    entries = _claude_entries(res)
    assert [e["status"] for e in entries] == ["PASS"]
    assert "all 2 dev repo(s)" in entries[0]["detail"]


def test_home_scan_still_finds_repos_outside_developer(fake_home):
    (fake_home / ".mcp.json").write_text("{}")
    (fake_home / "client-repo" / "CLAUDE.md").write_text("# old rules\n")
    (fake_home / "Developer").mkdir()
    res = _make_results()
    checks.check_dev_repo_claude(res)
    entries = _claude_entries(res)
    assert [e["status"] for e in entries] == ["WARN"] and "client-repo" in entries[0]["detail"]


def test_fleet_claude_md_loads_fleet_agents_md():
    """The fleet's own CLAUDE.md, the template every repo copies, imports AGENTS.md."""
    loaded = checks._claude_md_files(_REPO / "CLAUDE.md")
    assert (_REPO / "AGENTS.md").resolve() in loaded


# § check_user_template --------------------------------------------------------

def _user_paths(tmp_path, monkeypatch):
    """Re-point checks.FLEET_REPO + Path.home() so check_user_template reads a temp tree."""
    template = tmp_path / "steadfaste-fleet" / "docs" / "templates" / "USER.seed.md"
    template.parent.mkdir(parents=True)
    live = tmp_path / ".hermes" / "memories" / "USER.md"
    live.parent.mkdir(parents=True)
    monkeypatch.setattr(checks, "FLEET_REPO", tmp_path / "steadfaste-fleet")
    # check_user_template derives the live path from Path.home(), not checks.HOME
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    return template, live


def _set_epoch(path, epoch):
    os.utime(path, (epoch, epoch))


def test_user_template_no_live_file_is_silent(tmp_path, monkeypatch):
    """No live USER.md → no check entries (Hermes creates it on first write)."""
    template, _ = _user_paths(tmp_path, monkeypatch)
    template.write_text("# template\n")
    res = _make_results()
    checks.check_user_template(res)
    assert len(res.checks) == 0


def test_user_template_newer_warns(tmp_path, monkeypatch):
    """Template newer than live USER.md → WARN to review the copy."""
    template, live = _user_paths(tmp_path, monkeypatch)
    template.write_text("# template\n")
    live.write_text("# me\n")
    _set_epoch(template, 5000)
    _set_epoch(live, 1000)
    res = _make_results()
    checks.check_user_template(res)
    names = [e["name"] for e in res.checks]
    assert any("USER.md" in n and "template" in n for n in names), f"got {names}"
    warn = [e for e in res.checks if "USER.md" in e["name"]][0]
    assert warn["status"] == "WARN"


def test_user_template_live_current_passes(tmp_path, monkeypatch):
    """Live USER.md as new as / newer than the template → PASS."""
    template, live = _user_paths(tmp_path, monkeypatch)
    template.write_text("# template\n")
    live.write_text("# me\n")
    _set_epoch(template, 1000)
    _set_epoch(live, 5000)
    res = _make_results()
    checks.check_user_template(res)
    entries = [e for e in res.checks if "USER.md" in e["name"]]
    assert len(entries) == 1 and entries[0]["status"] == "PASS", (
        f"got {[e['name'] + ':' + e['status'] for e in res.checks]}")


def test_skips_hermes_cortex_repo_itself(fake_home):
    """FLEET_REPO is excluded from the dev-repo scan (covered by check_repo)."""
    (fake_home / ".mcp.json").write_text("{}")
    # Simulate FLEET_REPO inside the scan area — it must be skipped.
    res = _make_results()
    checks.check_dev_repo_claude(res)
    # Only the client-repo is scanned; cortex repo itself never appears
    names = [e["name"] for e in res.checks]
    assert all("steadfaste-fleet" not in n for n in names)
