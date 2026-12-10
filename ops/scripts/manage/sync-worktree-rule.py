#!/usr/bin/env python3
"""Bring every agent's instruction files to the current worktree rule.

Run by fleet-update on each host (Linux and macOS):
  1. Upserts one marked block into the user-level instruction file of each
     installed coding agent, so the rule applies in every project.
  2. In main checkouts anywhere under $HOME, replaces the OLD fleet wording in CLAUDE.md /
     AGENTS.md. Only exact old text is touched; a file with uncommitted changes
     is left alone. The edit is left uncommitted for the next agent to commit.

Report-only unless --apply. The rule text here is the single source;
tests/test_worktree_rule_sync.py pins the repo's own copies to it.
"""
from __future__ import annotations

import argparse
import importlib.util
import re
import subprocess
import sys
from pathlib import Path

REMOVE_WHEN = (
    "Remove a worktree you created as soon as its work is committed, pushed and the "
    "tree is clean; the branch stays, so do not wait for it to land. First keep or "
    "move any ignored file that exists only there (data, logs, results). Never remove "
    "another session's worktree without asking."
)
RULE = (
    "Work in the checkout you were started in. Create a git worktree only when "
    "another session holds a governance lock on that checkout (`check_repo_lock`) "
    "or it holds uncommitted changes that are not yours; then pass the worktree as "
    f"`repo_path` to `begin_change`. {REMOVE_WHEN} "
    "An uncommitted instruction-file update left by fleet-update counts as yours: commit it."
)
BEGIN = "<!-- BEGIN fleet-worktree-rule (managed by sync-worktree-rule.py) -->"
END = "<!-- END fleet-worktree-rule -->"
BLOCK = f"""{BEGIN}
## Worktrees

{RULE}

This replaces any "Worktrees only" or "one session = one worktree" instruction.
If a project's CLAUDE.md or AGENTS.md still says that, update it as part of your
change.
{END}
"""

# agent home directory -> its user-level instruction file
GLOBAL_FILES = {".claude": "CLAUDE.md", ".codex": "AGENTS.md",
                ".pi/agent": "AGENTS.md", ".config/opencode": "AGENTS.md"}

OLD_TEXT = [
    (re.compile(r"\*\*Worktrees only\.\*\*\s+Work\s+in\s+the\s+assigned\s+`git\s+worktree`\s+"
                r"branch,\s+never\s+the\s+main\s+checkout\."),
     f"**Worktrees only when needed.** {RULE}"),
    (re.compile(r"work in the assigned branch/worktree\."), "see the worktree rule below."),
    # the first 2026-12-10 wording
    (re.compile(r"Remove\s+your\s+worktree\s+once\s+its\s+branch\s+has\s+landed\."), REMOVE_WHEN),
]
SEED_ANCHOR = "see the worktree rule below."
# a hand-written copy of the rule in a user-level file; the managed block says it now
MANUAL_COPY = (
    "## Worktree cleanup (do not wait for the merge)\n\n"
    "Remove a worktree you created as soon as its work is committed, pushed and the tree "
    "is clean; the branch stays. Do not wait for the branch to land. First check for "
    "ignored files that exist only there (data, logs, results) and keep or move any that "
    "matter. Never remove another session's worktree without asking.\n"
)


def drop_manual_copy(text: str) -> str:
    """Remove that exact section, and the blank line it leaves doubled."""
    head, found, tail = text.partition(MANUAL_COPY)
    if not found:
        return text
    if head.endswith("\n\n"):
        if tail.startswith("\n"):
            tail = tail[1:]
        elif not tail:
            head = head[:-1]
    return head + tail


def upsert_block(text: str) -> str:
    if BEGIN in text and END in text.split(BEGIN, 1)[1]:
        head, rest = text.split(BEGIN, 1)
        tail = rest.split(END, 1)[1]
        tail = tail[1:] if tail.startswith("\n") else tail  # BLOCK ends with it
        return head + BLOCK + tail
    return (text.rstrip("\n") + "\n\n" if text.strip() else "") + BLOCK


def rewrite(text: str) -> str:
    for pattern, new in OLD_TEXT:
        text = pattern.sub(lambda _m, new=new: new, text)
    if SEED_ANCHOR in text and RULE not in text:
        text = text.rstrip("\n") + f"\n\n## Worktrees\n\n{RULE}\n"
    return text


def is_clean(repo: Path, name: str) -> bool:
    r = subprocess.run(["git", "-C", str(repo), "status", "--porcelain", "--", name],
                       capture_output=True, text=True)
    return r.returncode == 0 and not r.stdout.strip()


def _checkouts(home: Path) -> list:
    """The janitor's project search (it sits beside this script, repo and deployed)."""
    spec = importlib.util.spec_from_file_location(
        "agent_janitor_search", Path(__file__).resolve().parent / "agent-janitor.py")
    janitor = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(janitor)
    return janitor.find_checkouts(home)


def sync(home: Path, apply: bool) -> list[str]:
    done = []
    verb = "updated" if apply else "would update"
    for agent_dir, name in GLOBAL_FILES.items():
        folder = home / agent_dir
        if not folder.is_dir():
            continue
        path = folder / name
        old = path.read_text(encoding="utf-8") if path.exists() else ""
        new = drop_manual_copy(upsert_block(old))
        if new != old:
            if apply:
                path.write_text(new, encoding="utf-8")
            done.append(f"{verb} {path}")
    for repo in _checkouts(home):
        # main checkouts only; the fleet repo gets the text through git
        if repo.name == "steadfaste-fleet":
            continue
        for name in ("CLAUDE.md", "AGENTS.md"):
            path = repo / name
            try:
                if not path.is_file() or path.is_symlink():
                    continue
                old = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                done.append(f"skipped (unreadable) {path}")
                continue
            new = rewrite(old)
            if new == old:
                continue
            if not is_clean(repo, name):
                done.append(f"skipped (uncommitted changes) {path}")
                continue
            if apply:
                path.write_text(new, encoding="utf-8")
            done.append(f"{verb} {path}")
    return done


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--home", type=Path, default=Path.home())
    a = ap.parse_args(argv)
    for line in sync(a.home, a.apply):
        print(f"worktree-rule: {line}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
