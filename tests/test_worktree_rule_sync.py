#!/usr/bin/env python3
"""One worktree rule everywhere, and the per-host sync that applies it."""
from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "wt_rule", REPO / "ops" / "scripts" / "manage" / "sync-worktree-rule.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

COPIES = [
    "AGENTS.md",
    "CLAUDE.md",
    "docs/templates/AGENTS.seed.md",
    "docs/templates/AGENTS-loop-governance.md",
    "skills/autonomous-ai-agents/steadfaste-fleet/references/agents-loop-governance-template.md",
    "skills/devops/concurrent-session-isolation/SKILL.md",
    "docs/runbooks/multi-session-isolation.md",
]
OLD = ("8. **Worktrees only.** Work in the assigned `git worktree` branch, never\n"
       "   the main checkout. Do not modify unrelated files.\n")


@pytest.mark.parametrize("rel", COPIES)
def test_every_copy_carries_the_same_rule(rel):
    assert m.RULE in (REPO / rel).read_text(encoding="utf-8")


def _project(home: Path, name: str, text: str) -> Path:
    repo = home / name
    repo.mkdir()
    (repo / "CLAUDE.md").write_text(text)
    for args in (["init", "-q"], ["add", "CLAUDE.md"],
                 ["-c", "user.email=a@b.c", "-c", "user.name=t", "-c",
                  f"core.hooksPath={home}/nohooks", "commit", "-q", "-m", "seed"]):
        subprocess.run(["git", "-C", str(repo), *args], check=True)
    return repo / "CLAUDE.md"


def test_old_wording_is_replaced_and_the_global_block_is_idempotent(tmp_path):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "CLAUDE.md").write_text("# mine\n\nkeep this\n")
    project = _project(tmp_path, "proj", "# rules\n\n" + OLD)

    assert len(m.sync(tmp_path, apply=True)) == 2
    assert m.RULE in project.read_text() and "never\n   the main checkout" not in project.read_text()
    assert "Do not modify unrelated files." in project.read_text()
    mine = (tmp_path / ".claude" / "CLAUDE.md").read_text()
    assert mine.startswith("# mine\n\nkeep this\n") and mine.count(m.BEGIN) == 1
    assert m.sync(tmp_path, apply=True) == []


def test_uncommitted_file_and_report_mode_are_untouched(tmp_path):
    project = _project(tmp_path, "proj", OLD)
    assert m.sync(tmp_path, apply=False) == [f"would update {project}"]
    assert project.read_text() == OLD
    project.write_text(OLD + "someone's draft\n")
    assert m.sync(tmp_path, apply=True) == [f"skipped (uncommitted changes) {project}"]
    assert "someone's draft" in project.read_text()
    assert not (tmp_path / ".claude").exists()


def test_nested_projects_and_the_earlier_wording_are_updated(tmp_path):
    (tmp_path / "Developer" / "AI").mkdir(parents=True)
    old = _project(tmp_path / "Developer" / "AI", "deep", "# rules\n\n" + OLD)
    mid = _project(tmp_path / "Developer", "mid",
                   "# rules\n\nWork here. Remove your worktree once its branch\nhas landed. More.\n")
    m.sync(tmp_path, apply=True)
    assert m.RULE in old.read_text()
    assert m.REMOVE_WHEN in mid.read_text() and "has landed" not in mid.read_text()
    assert m.REMOVE_WHEN in m.RULE


def test_the_rule_does_not_wait_for_a_merge_and_protects_other_sessions():
    for phrase in ("Remove a worktree you created", "committed, pushed and the tree is clean",
                   "the branch stays", "ignored file", "another session's worktree without asking"):
        assert phrase in m.RULE, phrase
    assert "has landed" not in m.RULE


MANUAL = ("## Worktree cleanup (do not wait for the merge)\n\n"
          "Remove a worktree you created as soon as its work is committed, pushed and the tree is clean; "
          "the branch stays. Do not wait for the branch to land. First check for ignored files that exist "
          "only there (data, logs, results) and keep or move any that matter. Never remove another "
          "session's worktree without asking.\n")


def test_the_manual_duplicate_section_is_removed_and_nothing_else(tmp_path):
    (tmp_path / ".claude").mkdir()
    path = tmp_path / ".claude" / "CLAUDE.md"
    path.write_text("# mine\n\n" + m.BLOCK + MANUAL + "\n## Mine\n\nkeep\n")
    m.sync(tmp_path, apply=True)
    assert path.read_text() == "# mine\n\n" + m.BLOCK + "\n## Mine\n\nkeep\n\n" + m.CANDOR_BLOCK + "\n" + m.TEST_BLOCK
    edited = "# mine\n\n" + m.BLOCK + "\n" + MANUAL.replace("that matter", "you like")
    path.write_text(edited)
    m.sync(tmp_path, apply=True)
    assert path.read_text() == edited + "\n" + m.CANDOR_BLOCK + "\n" + m.TEST_BLOCK


def test_candor_rule_is_in_agents_md_and_both_blocks_coexist(tmp_path):
    assert m.CANDOR_RULE in (REPO / "AGENTS.md").read_text(encoding="utf-8")
    (tmp_path / ".codex").mkdir()
    path = tmp_path / ".codex" / "AGENTS.md"
    path.write_text(f"# mine\n\n{m.CANDOR_BEGIN}\nold wording\n{m.CANDOR_END}\n\ntail\n")
    m.sync(tmp_path, apply=True)
    text = path.read_text()
    assert text.count(m.CANDOR_BEGIN) == text.count(m.BEGIN) == 1
    assert m.CANDOR_RULE in text and m.RULE in text and "old wording" not in text
    assert text.startswith("# mine\n") and "\ntail\n" in text
    assert m.sync(tmp_path, apply=True) == []


def test_the_test_rule_reaches_every_installed_agent_and_the_hermes_skill(tmp_path):
    assert m.TEST_RULE in (REPO / "skills/software-development/execute-right/SKILL.md").read_text(encoding="utf-8")
    for folder in m.GLOBAL_FILES:
        (tmp_path / folder).mkdir(parents=True)
    m.sync(tmp_path, apply=True)
    for folder, name in m.GLOBAL_FILES.items():
        assert m.TEST_RULE in (tmp_path / folder / name).read_text(), folder


def test_known_bad_the_doctor_fails_an_agent_without_the_current_rules(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(REPO / "ops" / "scripts" / "manage"))
    from fleet_doctor import checks
    rows = []
    res = type("R", (), {"add": lambda self, *a: rows.append(a)})()
    monkeypatch.setattr(checks, "HOME", tmp_path)
    checks.check_shared_rules(res)
    assert rows.pop()[1] == "FAIL"  # the script is not deployed: never a pass
    scripts = tmp_path / ".steadfaste-fleet" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "sync-worktree-rule.py").write_text(Path(m.__file__).read_text())
    (tmp_path / ".codex").mkdir()
    checks.check_shared_rules(res)
    assert rows[-1][1] == "FAIL" and ".codex/AGENTS.md" in rows.pop()[2]
    for path, new in m.global_updates(tmp_path):
        path.write_text(new)
    checks.check_shared_rules(res)
    assert rows.pop()[1] == "PASS"
